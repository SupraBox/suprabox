"""Private listening log with an opt-in, account-bound outbox. No background identity."""
from contextlib import closing, contextmanager
import hashlib
import json
import re
import sqlite3
import time
from flask import Blueprint, abort, current_app, jsonify, request
import personal_access as privacy
import pipeline
import module_policy
import playlist_catalog

bp = Blueprint('listen_history', __name__, url_prefix='/api/listens')
SERVICES = ('jellyfin',)


@contextmanager
def database():
    with closing(sqlite3.connect(pipeline.STATE/'listens.sqlite')) as db, db:
        db.row_factory = sqlite3.Row
        db.execute('CREATE TABLE IF NOT EXISTS consent(owner,service,target,PRIMARY KEY(owner,service))')
        db.execute('''CREATE TABLE IF NOT EXISTS listens(owner,event,file,stamp,played,duration,reason,
                   qualified,started,PRIMARY KEY(owner,event))''')
        db.execute('CREATE INDEX IF NOT EXISTS qualified_files ON listens(owner,file) WHERE qualified=1')
        db.execute('''CREATE TABLE IF NOT EXISTS outbox(owner,event,service,target,status,
                   PRIMARY KEY(owner,event,service))''')
        db.execute('''CREATE TABLE IF NOT EXISTS live_listens(owner,event,target,device,item,file,stamp,updated,started,
                   PRIMARY KEY(owner,event))''')
        db.execute('BEGIN IMMEDIATE')
        yield db


def track(fid):
    if not isinstance(fid,str) or not re.fullmatch('[a-f0-9]{32}',fid):
        abort(400)
    rows = playlist_catalog.tracks({fid})
    return rows[0] if rows else None


def stamp(item):
    import library_ui
    f = library_ui.data['files'].get(item['fileId'])
    if not f or not f.get('stamp'):
        abort(409)
    return json.dumps(f['stamp'])


def settings(db,user):
    return dict(db.execute('SELECT service,target FROM consent WHERE owner=? AND service IN (?,?,?)',(user,'history','jellyfin','live')))


def destination(service,user):
    if not module_policy.enabled(service):
        return None,None
    from listen_services import connection
    adapter = current_app.config.get('LISTEN_CONNECTION',connection)
    result = adapter(service,user)
    if result:
        identity,send = result
        if identity and callable(send):
            return hashlib.sha256(identity.encode()).hexdigest(),send
    return None,None


def current_file(files,fid,saved):
    f = files.get(fid)
    if f and f.get('stamp') and saved == json.dumps(f['stamp']):
        return f


def album_plays(files, index):
    """Per-file counts for one private response. None means unavailable, not zero."""
    path = pipeline.STATE/'listens.sqlite'
    if not path.is_file():
        return None
    owner = privacy.account()
    ids = list({f['id'] for f in files if f.get('stamp') and
                f['stamp'] == index.get(f['id'], {}).get('stamp')})
    counts = {}
    try:
        # Album playback must remain available during history maintenance.
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=.2)) as db:
            db.execute('BEGIN')
            if 'history' not in settings(db, owner):
                return None
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset+500]
                params = ','.join('?' for _ in batch)
                rows = db.execute(f'''SELECT file,stamp,count(*) FROM listens
                    WHERE owner=? AND qualified=1 AND file IN ({params}) GROUP BY file,stamp''',
                    (owner, *batch))
                for fid,saved,n in rows:
                    if current_file(index,fid,saved):
                        counts[fid] = n
    except sqlite3.Error:
        return None
    return counts


def statistics(rows,files):
    """Count all playback time, but credit only qualified plays with current tags."""
    plays = played = 0
    charts = {key:{} for key in ('artists','albums','genres')}

    def credit(chart,name,n):
        if name:
            key = name.casefold()
            entry = charts[chart].setdefault(key,dict(name=name,plays=0))
            entry['plays'] += n

    for fid,saved,n,ms in rows:
        plays += n
        played += ms
        f = current_file(files,fid,saved) if n else None
        if not f:
            continue
        artist = (f.get('trackArtist') or f.get('artist') or '').strip()
        credit('artists',artist,n)
        album = (f.get('album') or '').strip()
        if album:
            owner = (f.get('artist') or '').strip() or artist
            credit('albums',owner+' · '+album if owner else album,n)
        seen = set()
        for value in f.get('genres') or [f.get('genre')]:
            genre = (value or '').strip()
            if genre and genre.casefold() not in seen:
                seen.add(genre.casefold())
                credit('genres',genre,n)

    def ranking(chart):
        return sorted(chart.values(),key=lambda entry:(-entry['plays'],entry['name'].casefold()))[:10]

    return dict(plays=plays,playedMs=played,**{key:ranking(chart) for key,chart in charts.items()})


@bp.get('')
def history():
    user = privacy.account()
    want_stats = request.args.get('stats')=='1'
    with database() as db:
        choices = settings(db,user)
        rows = db.execute('''SELECT event AS eventId,file AS fileId,stamp,played AS playedMs,duration AS durationMs,
            reason,qualified,started AS startedAt,
            (SELECT status FROM outbox o WHERE o.owner=listens.owner AND o.event=listens.event
             AND o.service='jellyfin') AS delivery FROM listens WHERE owner=? ORDER BY rowid DESC LIMIT 100''',(user,))
        events = [dict(row) for row in rows] if 'history' in choices else []
        counts = db.execute('SELECT status,count(*) FROM outbox WHERE owner=? AND service=? GROUP BY status',(user,'jellyfin'))
        counts = dict(counts)
        if want_stats and 'history' in choices:
            totals = db.execute('''SELECT file,stamp,sum(qualified),sum(played)
                FROM listens WHERE owner=? GROUP BY file,stamp''',(user,)).fetchall()
    import library_ui
    snapshot = library_ui.data
    files = snapshot['files']
    identities = snapshot.get('identities',{})
    for event in events:
        fid = event['fileId']
        f = current_file(files,fid,event.pop('stamp'))
        if f:
            event.update(title=f.get('title'),artist=f.get('trackArtist') or f.get('artist'),
                         album=f.get('album'))
            album_id = identities.get(fid,{}).get('albumId') or f.get('albumId')
            if album_id:
                event['albumId'] = album_id
    links = {}
    if request.args.get('connections')=='1':
        import jelly_config
        jf = privacy.owner()
        identity = jf['serverId']+'/'+jf['actor'] if jf else None
        label = jelly_config.connection()['users'].get(jf['actor']) if jf else None
        target = hashlib.sha256(identity.encode()).hexdigest() if identity else None
        links['jellyfin'] = dict(target=target,name=label,active=bool(target and choices.get('jellyfin')==target))
    enabled = {k:k in choices and module_policy.enabled(k) for k in SERVICES}
    enabled['history'] = 'history' in choices
    result = dict(live=bool(choices.get('live') and choices['live']==choices.get('jellyfin')),enabled=enabled,events=events,outbox=counts,links=links)
    if want_stats:
        result['stats'] = statistics(totals,files) if enabled['history'] else None
    return jsonify(result)


@bp.post('/consent')
def consent():
    user = privacy.account()
    data = request.get_json()
    if not isinstance(data,dict) or type(data.get('enabled')) is not bool:
        abort(400)
    service = data.get('service')
    if service not in ('history','live',*SERVICES):
        abort(400)
    target = 'local'
    if data['enabled'] and service!='history':
        target,_ = destination('jellyfin',user)
        if not target or data.get('target',target)!=target:
            abort(409)
    with database() as db:
        if not data['enabled'] or (service=='jellyfin' and settings(db,user).get('jellyfin')!=target):
            db.execute("DELETE FROM consent WHERE owner=? AND service='live'",(user,))
            db.execute("DELETE FROM live_listens WHERE owner=?",(user,))
        if data['enabled']:
            if service=='live' and settings(db,user).get('jellyfin')!=target:
                abort(409)
            if service!='history' and 'history' not in settings(db,user):
                abort(409)
            db.execute('DELETE FROM outbox WHERE owner=? AND service=? AND target<>?',(user,service,target))
            db.execute('INSERT OR REPLACE INTO consent VALUES (?,?,?)',(user,service,target))
        elif service=='history':
            db.execute('DELETE FROM consent WHERE owner=?',(user,))
            db.execute('DELETE FROM outbox WHERE owner=?',(user,))
        else:
            db.execute('DELETE FROM consent WHERE owner=? AND service=?',(user,service))
            db.execute('DELETE FROM outbox WHERE owner=? AND service=?',(user,service))
    return '',204


@bp.post('/clear')
def clear():
    user = privacy.account()
    if request.get_json() != {'confirm':True}:
        abort(400)
    with database() as db:
        db.execute('DELETE FROM live_listens WHERE owner=?',(user,))
        db.execute('DELETE FROM listens WHERE owner=?',(user,))
        db.execute('DELETE FROM outbox WHERE owner=?',(user,))
    return '',204


def live_report(user,event,item,position,paused):
    import listen_services
    target,_=destination('jellyfin',user)
    owner=privacy.owner()
    if not owner or not target:
        return '',204
    key=user,event
    with database() as db:
        choices=settings(db,user)
        if choices.get('live')!=target or choices.get('jellyfin')!=target:
            return '',204
        if db.execute('SELECT 1 FROM listens WHERE owner=? AND event=?',key).fetchone():
            return '',204
        prior=db.execute('SELECT * FROM live_listens WHERE owner=? AND event=?',key).fetchone()
    if prior:
        if not prior['started'] or prior['target']!=target or prior['device']!=owner['deviceId']:
            return '',204
        item_id=prior['item']
        phase='progress'
    else:
        item_id,_=listen_services.resolve(owner,item)
        if not item_id:
            return '',204
        phase='start'
    with database() as db:
        if settings(db,user).get('live')!=target or db.execute(
                'SELECT 1 FROM listens WHERE owner=? AND event=?',key).fetchone():
            return '',204
        if prior:
            if prior['file']!=item['fileId'] or prior['stamp']!=stamp(item):
                return '',204
            db.execute('UPDATE live_listens SET updated=? WHERE owner=? AND event=?',(time.time(),*key))
        else:
            db.execute('DELETE FROM live_listens WHERE updated<?',(time.time()-86400,))
            # Claim before POST, including if the remote response is lost.
            if not db.execute('INSERT OR IGNORE INTO live_listens VALUES (?,?,?,?,?,?,?,?,0)',
                    (*key,target,owner['deviceId'],item_id,item['fileId'],stamp(item),time.time())).rowcount:
                return '',204
    try:
        listen_services.report(owner,item_id,event,phase,position,paused)
    except listen_services.playlist_session.ERRORS:
        return '',204
    if phase=='start':
        with database() as db:
            db.execute('UPDATE live_listens SET started=1 WHERE owner=? AND event=?',key)
    return jsonify(active=True)


@bp.post('')
def record():
    user = privacy.account()
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    event,played,duration,reason = (data.get(k) for k in ('eventId','playedMs','durationMs','reason'))
    if (not isinstance(event,str) or not re.fullmatch('[a-f0-9]{32}',event)
            or type(played) is not int or type(duration) is not int or not 0<=played<=duration<=86400000
            or duration<=0 or reason not in ('ended','skip','stop','progress')):
        abort(400)
    with database() as db:
        if 'history' not in settings(db,user):
            return '',204
        if reason=='progress' and 'live' not in settings(db,user):
            return '',204
    position=data.get('positionMs',played)
    if type(position) is not int or not 0<=position<=duration or type(data.get('paused',False)) is not bool:
        abort(400)
    item = track(data.get('id'))
    if not item or abs(duration-item['durationMs'])>2000:
        abort(409)
    duration = item['durationMs']
    if reason=='progress':
        return live_report(user,event,item,min(duration,position),data.get('paused',False))
    played = min(duration,played)
    qualified = duration>30000 and (played*2>=duration or played>=240000)
    with database() as db:
        choices = settings(db,user)
        if 'history' not in choices:
            return '',204
        added = db.execute('INSERT OR IGNORE INTO listens VALUES (?,?,?,?,?,?,?,?,?)',
            (user,event,item['fileId'],stamp(item),played,duration,reason,qualified,int(time.time())-played//1000))
        session=db.execute('SELECT * FROM live_listens WHERE owner=? AND event=?',(user,event)).fetchone()
        if session and added.rowcount:
            db.execute('DELETE FROM live_listens WHERE owner=? AND event=?',(user,event))
            db.execute("INSERT INTO outbox VALUES (?,?,'jellyfin',?,'uncertain')",(user,event,session['target']))
        elif added.rowcount and qualified:
            for service in SERVICES:
                if service in choices and module_policy.enabled(service):
                    db.execute("INSERT INTO outbox VALUES (?,?,?,?,'pending')",(user,event,service,choices[service]))
    if session and added.rowcount:
        import listen_services
        target,_=destination('jellyfin',user)
        owner=privacy.owner()
        with database() as db:
            allowed=settings(db,user).get('live')==session['target']
        if session['started'] and allowed and target==session['target'] and owner and owner['deviceId']==session['device']:
            try:
                listen_services.report(owner,session['item'],event,'stop',min(position,duration),False)
            except listen_services.playlist_session.ERRORS:
                pass  # Never follow an ambiguous session with a second play-count request.
            else:
                with database() as db:
                    db.execute("UPDATE outbox SET status='reported' WHERE owner=? AND event=? AND service='jellyfin'",(user,event))
    return jsonify(qualified=qualified,duplicate=not added.rowcount)


@bp.post('/flush')
def flush():
    user = privacy.account()
    sent = 0
    rows = []
    for service in SERVICES:
        with database() as db:
            if not db.execute("SELECT 1 FROM outbox WHERE owner=? AND service=? AND status='pending'",
                              (user,service)).fetchone():
                continue
        target,send = destination(service,user)
        if not send:
            continue
        with database() as db:
            rows = db.execute("""SELECT listens.* FROM listens JOIN outbox USING(owner,event)
                WHERE owner=? AND service=? AND target=? AND status='pending'
                ORDER BY listens.rowid LIMIT 5""",(user,service,target)).fetchall()
        for row in rows:
            item = track(row['file'])
            key = user,row['event'],service,target
            with database() as db:
                if not module_policy.enabled(service) or settings(db,user).get(service)!=target:
                    break
                # Commit the claim before I/O. A crash or uncertain reply never replays a write.
                claimed = db.execute("""UPDATE outbox SET status='uncertain'
                    WHERE owner=? AND event=? AND service=? AND target=? AND status='pending'""",key)
                if not claimed.rowcount:
                    continue
            status = 'unavailable'
            if item and stamp(item)==row['stamp']:
                try:
                    status = send(item,row['started'])
                except Exception:
                    status = 'uncertain'
                if status not in ('sent','pending','unavailable','conflict'):
                    status = 'uncertain'
            with database() as db:
                db.execute("UPDATE outbox SET status=? WHERE owner=? AND event=? AND service=? AND target=?",
                           (status,*key))
            sent += status=='sent'
    return jsonify(sent=sent,more=bool(sent and len(rows)==5))


def signals():
    """Only recent data of the requesting account, and only while opted in."""
    user = privacy.account()
    with database() as db:
        if 'history' not in settings(db,user):
            return []
        rows = db.execute('SELECT file,stamp,qualified,reason FROM listens WHERE owner=? ORDER BY rowid DESC LIMIT 500',(user,))
        return [dict(row) for row in rows]


@bp.get('/favorites')
def list_favorites():
    from track_favorites import collection
    return collection()


@bp.post('/favorites')
def favorite_tracks():
    from track_favorites import favorites
    return favorites()
