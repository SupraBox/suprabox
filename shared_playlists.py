"""Shared local track lists. Membership conveys no profile or Jellyfin access."""
from contextlib import closing,contextmanager
import hashlib
import re
import secrets
import sqlite3
from flask import Blueprint,abort,jsonify,request
import music_radio
import personal_access
import pipeline
import playlist_engine

bp = Blueprint('shared_playlists',__name__,url_prefix='/api/playlists/shared')


def member_id():
    return hashlib.sha256(('shared-list:'+personal_access.account()).encode()).hexdigest()


@contextmanager
def database():
    with closing(sqlite3.connect(pipeline.STATE/'shared-playlists.sqlite')) as db,db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE IF NOT EXISTS lists(id TEXT PRIMARY KEY,owner,name,family,revision)')
        db.execute('CREATE TABLE IF NOT EXISTS members(list,account,role,accepted,PRIMARY KEY(list,account))')
        db.execute('CREATE TABLE IF NOT EXISTS songs(list,file,stamp,approved,PRIMARY KEY(list,file))')
        db.execute('BEGIN IMMEDIATE')
        yield db


def safe(track):
    return playlist_engine.eligible('Route en famille',dict(music_radio.enrich(track),familyApproved=True),0)


def membership(db,key,user):
    row = db.execute('''SELECT lists.*,role,accepted FROM lists JOIN members ON id=list
                       WHERE id=? AND account=?''',(key,user)).fetchone()
    if not row:
        abort(404)
    return row


def summary(row):
    return dict(id=row['id'],name=row['name'],family=bool(row['family']),revision=row['revision'],
                role=row['role'],pending=not row['accepted'])


@bp.get('')
def index():
    user = member_id()
    with database() as db:
        rows = db.execute('SELECT lists.*,role,accepted FROM lists JOIN members ON id=list WHERE account=?',(user,))
        return jsonify(memberId=user,lists=[summary(row) for row in rows])


@bp.get('/<key>')
def detail(key):
    user = member_id()
    with database() as db:
        row = membership(db,key,user)
        if not row['accepted']:
            abort(403)
        items = db.execute('SELECT * FROM songs WHERE list=? ORDER BY rowid',(key,)).fetchall()
        result = summary(row)
        if row['role']=='owner':
            result['members'] = [dict(m) for m in db.execute(
                'SELECT account AS memberId,role,accepted FROM members WHERE list=?',(key,))]
    rows = music_radio.inventory()
    tracks,pending,unavailable = [],[],[]
    for item in items:
        t = rows.get(item['file'])
        if not t or t['stamp']!=item['stamp'] or (row['family'] and not safe(t)):
            unavailable.append(item['file'])
        elif item['approved']:
            tracks.append(music_radio.public(t))
        elif row['role']=='owner':
            pending.append(music_radio.public(t))
    result['tracks'] = tracks
    if row['role']=='owner':
        result.update(proposals=pending,unavailable=unavailable)
    return jsonify(result)


@bp.post('')
def change():
    user = member_id()
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    action = data.get('action')
    if action=='create':
        name,family = data.get('name'),data.get('family',False)
        if not isinstance(name,str) or not 1<=len(name.strip())<=120 or type(family)!=bool:
            abort(400)
        key = secrets.token_hex(16)
        with database() as db:
            db.execute('INSERT INTO lists VALUES (?,?,?,?,1)',(key,user,name.strip(),family))
            db.execute("INSERT INTO members VALUES (?,?,'owner',1)",(key,user))
        return jsonify(id=key,revision=1),201
    key,rev = data.get('id'),data.get('revision')
    if not isinstance(key,str) or type(rev)!=int:
        abort(400)
    with database() as db:
        row = membership(db,key,user)
        if row['revision']!=rev:
            abort(409)
        role = row['role']
        if action=='leave' and role!='owner':
            db.execute('DELETE FROM members WHERE list=? AND account=?',(key,user))
        elif action=='accept' and not row['accepted']:
            db.execute('UPDATE members SET accepted=1 WHERE list=? AND account=?',(key,user))
        elif not row['accepted']:
            abort(403)
        elif action in ('invite','revoke'):
            if role!='owner':
                abort(403)
            target = data.get('memberId')
            if not isinstance(target,str) or not re.fullmatch('[a-f0-9]{64}',target) or target==user:
                abort(400)
            if action=='invite':
                right = data.get('role')
                if right not in ('viewer','editor'):
                    abort(400)
                db.execute('INSERT OR REPLACE INTO members VALUES (?,?,?,0)',(key,target,right))
            else:
                db.execute('DELETE FROM members WHERE list=? AND account=?',(key,target))
        elif action=='delete' and role=='owner' and data.get('confirm') is True:
            db.execute('DELETE FROM songs WHERE list=?',(key,))
            db.execute('DELETE FROM members WHERE list=?',(key,))
            db.execute('DELETE FROM lists WHERE id=?',(key,))
            return '',204
        elif action in ('add','remove','approve'):
            if role=='viewer' or (role!='owner' and (action=='approve' or (row['family'] and action=='remove'))):
                abort(403)
            fid = data.get('fileId')
            if not isinstance(fid,str):
                abort(400)
            if action=='remove':
                if not db.execute('DELETE FROM songs WHERE list=? AND file=?',(key,fid)).rowcount:
                    abort(404)
            else:
                edit(db,row,action,fid,data.get('confirm') is True)
        else:
            abort(403)
        db.execute('UPDATE lists SET revision=revision+1 WHERE id=?',(key,))
    return jsonify(id=key,revision=rev+1)


def edit(db,row,action,fid,confirm):
    key = row['id']
    rows = music_radio.inventory()
    t = rows.get(fid)
    if not t:
        abort(404)
    if row['family'] and not safe(t):
        abort(409)
    if action=='approve':
        if not row['family'] or not confirm:
            abort(400)
        if not db.execute('UPDATE songs SET approved=1 WHERE list=? AND file=? AND stamp=? AND approved=0',
                          (key,fid,t['stamp'])).rowcount:
            abort(409)
        return
    existing = [r[0] for r in db.execute('SELECT file FROM songs WHERE list=?',(key,))]
    groups = playlist_engine.version_groups(rows.values())
    if len(existing)>=500 or any(groups.get(k)==groups[fid] for k in existing):
        abort(409)
    db.execute('INSERT INTO songs VALUES (?,?,?,?)',(key,fid,t['stamp'],not row['family']))
