"""One Core process, one outstanding invitation. No inbound port on the agent."""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time

from flask import Blueprint, abort, g, jsonify, request
import accounts
import bridge_qr
import system_updates as updates
from bridge_release import release

bp = Blueprint('bridge_agents', __name__)
ROLES = {'bridge':'dlna-relay', 'display':'display-read'}
_lock = threading.Lock()
_pending = None


def _body():
    if not request.is_secure or request.args:
        abort(403)
    request.max_content_length = 1024
    body = request.get_json()
    if not isinstance(body, dict):
        abort(400)
    return body


def _admin(uid):
    with accounts._db() as db:
        return bool(db.execute("SELECT 1 FROM users WHERE id=? AND enabled=1 AND role='admin'", (uid,)).fetchone())


@bp.post('/admin/agents/pair')
def invite():
    global _pending
    body = _body()
    owner = g.access_user['id']
    with _lock:
        if set(body)=={'cancel'}:
            if _pending and _pending['owner']==owner and body['cancel']==_pending['id']:
                _pending = None
            return '',204
        name, kind = body.get('name'), body.get('kind')
        if (set(body)!={'name','kind'} or not isinstance(kind,str) or kind not in ROLES
                or not isinstance(name,str) or not name.strip() or len(name)>64 or not name.isprintable()):
            abort(400)
        if _pending and _pending['until']>time.monotonic() and _pending['owner']!=owner:
            abort(409)
        if kind=='bridge':
            with updates.database() as db:
                if db.execute('SELECT 1 FROM agents WHERE capabilities=?',(json.dumps(['dlna-relay']),)).fetchone():
                    abort(409)
        code = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(10))
        _pending = dict(id=secrets.token_hex(16), owner=owner, name=name.strip(), kind=kind, tries=5,
                        digest=hashlib.sha256(code.encode()).digest(), until=time.monotonic()+180)
        return jsonify(invitation=_pending['id'], code=code, qr=bridge_qr.matrix(code), expiresAt=int(time.time())+180)


@bp.post('/api/v1/agents/pair')
def exchange():
    global _pending
    body = _body()
    code, version = body.get('code'), body.get('version')
    if (set(body)!={'code','version','kind'} or not isinstance(code,str) or not code.isascii()
            or not updates.valid_version(version)):
        abort(400)
    with _lock:
        item = _pending
        if not item or item['until']<=time.monotonic():
            _pending = None
            abort(403)
        if (not hmac.compare_digest(item['digest'],hashlib.sha256(code.upper().encode()).digest())
                or item['kind']!=body['kind']):
            item['tries'] -= 1
            if not item['tries']:
                _pending = None
            abort(403)
        _pending = None
        if not _admin(item['owner']):
            abort(403)
        capability = ROLES[item['kind']]
        try:
            uid, token = updates.register_agent(item['name'],version,[capability],owner=item['owner'])
        except ValueError:
            abort(409)
    return jsonify(id=uid,credential=uid+'.'+token,capabilities=[capability])


def authorize():
    if not request.is_secure or request.args:
        abort(403)
    match = re.fullmatch(r'Bearer ([a-f0-9]{32})\.([a-f0-9]{64})',request.headers.get('Authorization',''))
    if not match:
        abort(403)
    uid, token = match.groups()
    try:
        with updates.database(existing=True) as db:
            row = db.execute('''SELECT digest,capabilities,owner FROM agents
                              JOIN agent_owners ON agents.id=agent_owners.agent WHERE id=?''',(uid,)).fetchone()
    except sqlite3.Error:
        abort(403)
    if not row or not hmac.compare_digest(row['digest'],hashlib.sha256(token.encode()).digest()):
        abort(403)
    kind = next((k for k,v in ROLES.items() if json.loads(row['capabilities'])==[v]),None)
    if not kind or (request.endpoint=='bridge_agents.display' and kind!='display') or not _admin(row['owner']):
        abort(403)
    g.agent_id, g.agent_kind, g.agent_owner = uid, kind, row['owner']


@bp.post('/api/v1/agents/status')
def status():
    body = _body()
    version = body.get('version')
    if set(body)!={'version'} or not updates.valid_version(version):
        abort(400)
    with updates.database(existing=True) as db:
        if not db.execute('UPDATE agents SET version=?,seen=? WHERE id=?',
                          (version,int(time.time()),g.agent_id)).rowcount:
            abort(403)
        channel = db.execute('SELECT channel FROM settings').fetchone()[0]
    return jsonify(kind=g.agent_kind,channel=channel,**release(g.agent_kind,channel,version))


TV_VIEWS = ('immersif', 'audiophile', 'paroles')


TV_ACCENTS = ('green', 'orange', 'red', 'blue', 'violet')


def _accent(db, owner):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tv_accents'").fetchone():
        row = db.execute('SELECT accent FROM tv_accents WHERE owner=?',(owner,)).fetchone()
        if row and row['accent'] in TV_ACCENTS:
            return row['accent']
    return 'green'


def _choice(db, owner):
    # Older databases have no preference until the first explicit selection.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tv_choices'").fetchone():
        row = db.execute('SELECT view,revision FROM tv_choices WHERE owner=?',(owner,)).fetchone()
        if row and row['view'] in TV_VIEWS:
            return row['view'], row['revision']
    return TV_VIEWS[0], '0'


def _avr_wake(db, owner):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='avr_wake'").fetchone()
                and db.execute("SELECT 1 FROM avr_wake WHERE owner=?",(owner,)).fetchone())


def _power(db, owner):
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tv_power'").fetchone():
        row = db.execute('SELECT idle,eco,cec FROM tv_power WHERE owner=?',(owner,)).fetchone()
        if row:
            return dict(idle=row[0],eco=row[1],cec=bool(row[2]))
    return dict(idle=2,eco=10,cec=False)


@bp.route('/api/player/tv',methods=['GET','POST'])
def player_tv():
    owner = g.access_user['id']
    choice = accent = None
    writing = request.method == 'POST'
    if not request.is_secure or request.args:
        abort(403)
    if writing:
        body = _body()
        if (not body or set(body)-{'view','accent','power'}
                or ('view' in body and body['view'] not in TV_VIEWS)
                or ('accent' in body and body['accent'] not in TV_ACCENTS)):
            abort(400)
        if 'power' in body:
            power = body['power']
            if not (isinstance(power,dict) and set(power) in ({'idle','eco','cec'},{'idle','eco','cec','avr'})
                    and type(power.get('avr',False)) is bool
                    and type(power['idle']) is int and type(power['eco']) is int
                    and 1 <= power['idle'] < power['eco'] <= 1440 and type(power['cec']) is bool):
                abort(400)
        choice, accent = body.get('view'), body.get('accent')
    if not (updates.pipeline.STATE/'system-updates.sqlite3').is_file():
        if writing:
            abort(409)
        return jsonify(available=False,online=False,view=TV_VIEWS[0])
    with updates.database(existing=True) as db:
        if writing:
            db.execute('BEGIN IMMEDIATE')
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='agent_owners'").fetchone():
            if writing:
                abort(409)
            return jsonify(available=False,online=False,view=TV_VIEWS[0])
        count,seen = db.execute("""SELECT count(*),MAX(seen) FROM agents
            JOIN agent_owners ON agents.id=agent_owners.agent
            WHERE owner=? AND capabilities=?""",(owner,json.dumps([ROLES['display']]))).fetchone()
        if writing:
            if not count:
                abort(409)
            if 'power' in body:
                db.execute('CREATE TABLE IF NOT EXISTS tv_power(owner TEXT PRIMARY KEY,idle INTEGER,eco INTEGER,cec INTEGER)')
                db.execute('INSERT OR REPLACE INTO tv_power VALUES(?,?,?,?)',
                           (owner,power['idle'],power['eco'],power['cec']))
                if 'avr' in power:
                    db.execute('CREATE TABLE IF NOT EXISTS avr_wake(owner TEXT PRIMARY KEY)')
                    if power['avr']:
                        db.execute('INSERT OR IGNORE INTO avr_wake VALUES(?)',(owner,))
                    else:
                        db.execute('DELETE FROM avr_wake WHERE owner=?',(owner,))
            if accent and accent != _accent(db, owner):
                db.execute('CREATE TABLE IF NOT EXISTS tv_accents(owner TEXT PRIMARY KEY,accent TEXT NOT NULL)')
                db.execute('INSERT OR REPLACE INTO tv_accents VALUES(?,?)',(owner,accent))
        if choice:
            db.execute("""CREATE TABLE IF NOT EXISTS tv_choices(
                owner TEXT PRIMARY KEY,view TEXT NOT NULL,revision TEXT NOT NULL)""")
            db.execute('INSERT OR REPLACE INTO tv_choices VALUES(?,?,?)',
                       (owner,choice,secrets.token_hex(12)))
        view,_ = _choice(db,owner)
        power = _power(db, owner)
        if _avr_wake(db,owner):
            power['avr']=True
    return jsonify(available=bool(count),online=bool(seen and time.time()-seen<updates.PRESENCE_SECONDS),
                   view=view,power=power)


@bp.get('/api/v1/display')
def display():
    uid = g.agent_owner
    view = request.headers.get('X-SupraBox-Display')
    import display_state
    now = int(time.time())
    with updates.database(existing=True) as db:
        row = db.execute('SELECT seen FROM agents WHERE id=?',(g.agent_id,)).fetchone()
        if not row:
            abort(403)
        if (row['seen'] or 0)<now-60:
            db.execute('UPDATE agents SET seen=? WHERE id=?',(now,g.agent_id))
        mode, revision = _choice(db,uid)
        power = _power(db,uid) if view=='state' else None
        accent = _accent(db,uid) if view=='state' else None
        # A display can follow guest playback only on its uniquely paired relay.
        rows=db.execute("""SELECT id FROM agents JOIN agent_owners ON agents.id=agent_owners.agent
                           WHERE owner=? AND capabilities=?""",(uid,json.dumps([ROLES['bridge']]))).fetchall()
        relay=rows[0][0] if len(rows)==1 else ''
    if view in ('state','cover'):
        if view=='state':
            return jsonify(
                **display_state.snapshot(uid,relay),tvView=mode,tvRevision=revision,tvAccent=accent,tvPower=power)
        data=display_state.cover(uid,relay)
        return (data,200,{'Content-Type':'image/jpeg'}) if data else ('',404)
    # Older display clients also receive only a verified HDMI projection.
    state=display_state.snapshot(uid,relay)
    if not state['active']:
        return jsonify(track=None)
    track=state['track']
    return jsonify(track=dict(title=track['title'],artist=track['artist'],
                              duration=(state['durationMs'] or 0)/1000,
                              position=state['positionMs']/1000,playing=state['playing']))
