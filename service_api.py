"""Versioned integrations with independent scopes. Never grant a browser session or music file access."""
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time

from flask import after_this_request, Blueprint, abort, current_app, g, jsonify, request

import library_ui
import pipeline as m

bp = Blueprint('service_api', __name__)
_lock = threading.Lock()
_pending = {}
_last_use = {}
DAY = 86400
FILE = 'integration-grants.json'


def _hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _read():
    path = m.STATE / FILE
    if path.is_symlink():
        abort(503)
    rows = json.loads(path.read_bytes()) if path.exists() else {}
    return {k:v for k,v in rows.items() if v['expires'] > time.time()}


def _save(rows):
    with tempfile.NamedTemporaryFile('w',dir=m.STATE,delete=False) as out:
        try:
            json.dump(rows,out)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name,m.STATE / FILE)
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)


def _prune():
    for key in list(_pending):
        if _pending[key]['expires'] <= time.time():
            del _pending[key]


def _info(key,row):
    return dict(id=key, days=row.get('days',90),
                lastUsed=max(row.get('lastUsed',0),_last_use.get(key,0)) or None,
                **{k:row[k] for k in ('label','scope','expires')})


def _track_use(key):
    @after_this_request
    def record(response):
        if 200 <= response.status_code < 300:
            with _lock:
                now=int(time.time())
                # HDMI polls every five seconds. Limit persistent writes to one per hour.
                if key in _last_use and now//3600 == _last_use[key]//3600:
                    _last_use[key]=now
                    return response
                _last_use[key]=now
                rows=_read()
                if key not in rows:
                    _last_use.pop(key,None)
                elif now//3600 != rows[key].get('lastUsed',0)//3600:
                    rows[key]['lastUsed']=now
                    try:
                        _save(rows)
                    except OSError:
                        # A completed playback command must not be retried for a telemetry failure.
                        current_app.logger.warning('Could not persist application key usage')
        return response


@bp.route('/admin/service-access',methods=['GET','POST'])
def manage():
    with _lock:
        rows = _read()
        _prune()
        for expired in _last_use.keys()-rows.keys():
            _last_use.pop(expired)
        if request.method=='GET':
            return jsonify(secure=request.is_secure, grants=[_info(k,v) for k,v in rows.items()],
                           pending=[_info(k,v) for k,v in _pending.items()])
        data=request.get_json()
        if not isinstance(data,dict):
            abort(400)
        if data.get('action')=='revoke':
            key=data.get('id')
            if not isinstance(key,str):
                abort(400)
            if key in rows:
                del rows[key]
                _last_use.pop(key,None)
                _save(rows)
            elif not _pending.pop(key,None):
                abort(404)
            return '',204
        if not request.is_secure:
            abort(403)
        days=data.get('days',90)
        if type(days) is not int or not 1<=days<=365:
            abort(400)
        if data.get('action')=='renew':
            key=data.get('id')
            if not isinstance(key,str) or key not in rows:
                abort(404)
            row=rows[key]
            if 'owner' in row and (row['owner']!=g.access_user['id'] or _bridge(row['owner'])!=row['bridge']):
                abort(403)
            expiry=int(time.time())+days*DAY
            if expiry<=row['expires']:
                abort(400)
            row.update(expires=expiry,days=days,lastUsed=_last_use.get(key,row.get('lastUsed',0)))
            _save(rows)
            return jsonify(_info(key,row))
        label=data.get('label')
        scope=data.get('scope')
        if (data.get('action')!='pair' or not isinstance(label,str) or not label.isprintable()
                or not 1<=len(label.strip())<=48 or scope not in ('stats','catalog','bridge-player','bridge-shared')):
            abort(400)
        if len(_pending)+len(rows)>=32:
            abort(409)
        key=secrets.token_hex(12)
        code=secrets.token_urlsafe(24)
        target={}
        if scope in ('bridge-player','bridge-shared'):
            owner=g.access_user['id']
            target=dict(owner=owner,bridge=_bridge(owner))
        _pending[key]=dict(**target,days=days,label=label.strip(),scope=scope,digest=_hash(code),expires=int(time.time())+300)
        return jsonify(id=key,code=code)


def personal_key(uid, data):
    """Called from the user's authenticated, CSRF-checked player settings."""
    import ha_player
    if not request.is_secure:
        abort(403)
    name=ha_player.account(uid)
    with _lock:
        rows=_read()
        _prune()
        owned={k:v for k,v in rows.items() if v.get('owner')==uid and v['scope']=='player-account'}
        if data['action']=='haPalette':
            accent,theme=data.get('accent'),data.get('theme')
            if accent not in ('green','orange','red','blue','violet') or theme not in ('dark','light'):
                abort(400)
            palette=dict(accent=accent,theme=theme)
            if any(row.get('palette')!=palette for row in owned.values()):
                for row in owned.values():
                    row['palette']=palette
                _save(rows)
            return jsonify(ok=True)
        if data['action']=='haKeys':
            return jsonify(keys=[dict(_info(k,v),albums=bool(v.get('albums'))) for k,v in owned.items()])
        if data['action']=='haAlbums':
            key=data.get('key')
            if not isinstance(key,str) or key not in owned:
                abort(404)
            if type(data.get('enabled')) is not bool:
                abort(400)
            owned[key]['albums']=data['enabled']
            _save(rows)
            return jsonify(ok=True)
        if data['action']=='haRevoke':
            if data.get('key') not in owned:
                abort(404)
            del rows[data['key']]
            _save(rows)
            return jsonify(ok=True)
        if len(_pending)+len(rows)>=32 or len(owned)>=8:
            abort(429)
        code=secrets.token_urlsafe(24)
        key=secrets.token_hex(12)
        _pending[key]=dict(owner=uid,days=90,label=('Home Assistant · '+name)[:48],
                           scope='player-account',digest=_hash(code),expires=int(time.time())+300,
                           bridge=ha_player.identity(uid))
        return jsonify(code=code)


def authorize():
    """Called only for the explicit service routes in access_policy.guard."""
    if not request.is_secure:
        abort(403)
    if request.endpoint=='service_api.exchange':
        return
    scheme,_,value=request.headers.get('Authorization','').partition(' ')
    if scheme.lower()!='bearer' or not 32<=len(value)<=100:
        abort(401)
    with _lock:
        digest=_hash(value)
        for key,row in _read().items():
            if hmac.compare_digest(digest,row['digest']):
                g.service_scope=row['scope']
                if g.service_scope=='player-account':
                    if request.endpoint!='service_api.bridge_player':
                        abort(403)
                    g.ha_uid,g.ha_grant=row['owner'],key
                    g.ha_palette=row.get('palette',{})
                    g.ha_albums=row.get('albums') is True
                if g.service_scope in ('bridge-player','bridge-shared'):
                    if request.endpoint!='service_api.bridge_player' or _bridge(row['owner'])!=row['bridge']:
                        abort(403)
                    g.bridge_owner,g.bridge_id=row['owner'],row['bridge']
                _track_use(key)
                return
    abort(401)


@bp.post('/api/v1/pair')
def exchange():
    data=request.get_json()
    code=data.get('code') if isinstance(data,dict) else None
    if not isinstance(code,str) or len(code)!=32:
        abort(401)
    with _lock:
        _prune()
        digest=_hash(code)
        for key,row in _pending.items():
            if hmac.compare_digest(row['digest'],digest):
                if data.get('scope',row['scope'])!=row['scope']:
                    abort(403)
                if row['scope'] in ('bridge-player','bridge-shared') and (data.get('scope')!=row['scope'] or
                        _bridge(row['owner'])!=row['bridge']):
                    abort(403)
                extra={}
                if row['scope']=='player-account':
                    import ha_player
                    if data.get('scope')!='player-account':
                        abort(403)
                    extra['account']=ha_player.account(row['owner'])
                token=secrets.token_urlsafe(32)
                rows=_read()
                rows[key]=dict(row,digest=_hash(token),expires=int(time.time())+row.get("days",90)*DAY)
                _save(rows)
                del _pending[key]
                return jsonify(token=token,**extra,**_info(key,rows[key]),
                               **({'bridge':row['bridge']} if 'bridge' in row else {}))
    abort(401)


@bp.get('/api/v1/status')
def status():
    lib=library_ui
    return jsonify(api=1,scope=g.service_scope,albums=len(lib.albums),files=len(lib.data['files']),
                   partial=bool(lib.data.get('partial')),busy=bool(lib.state.get('busy')))


@bp.get('/api/v1/albums')
def albums():
    if g.service_scope!='catalog':
        abort(403)
    offset=request.args.get('offset','0')
    if not offset.isascii() or not offset.isdigit() or len(offset)>9:
        abort(400)
    offset=int(offset)
    lib=library_ui
    if lib.data.get('partial') or lib.state.get('busy') or not lib.data.get('time'):
        abort(503)
    catalog=lib.albums
    revision=str(lib.data['time'])+'-'+str(lib.state.get('revision',0))
    if (offset or 'revision' in request.args) and request.args.get('revision')!=revision:
        abort(409)
    from itertools import islice
    page=[dict(id=a.get('albumId') or a['id'],artist=a.get('artist'),title=a.get('album'),
               year=a.get('year'),formats=a.get('formats',[])) for a in islice(catalog.values(),offset,offset+100)]
    if catalog is not lib.albums or lib.state.get('busy'):
        abort(409)
    return jsonify(revision=revision,items=page,nextOffset=offset+100 if offset+100<len(catalog) else None)


def _bridge(owner):
    import sqlite3
    import bridge_agents
    import system_updates
    if not bridge_agents._admin(owner):
        abort(403)
    try:
        with system_updates.database(existing=True) as db:
            rows=db.execute("""SELECT id FROM agents JOIN agent_owners ON agents.id=agent_owners.agent
                               WHERE owner=? AND capabilities=?""",(owner,json.dumps(['dlna-relay']))).fetchall()
    except sqlite3.Error:
        abort(409)
    if len(rows)!=1:
        abort(409)
    return rows[0]['id']


@bp.route('/api/v1/bridge-player',methods=['GET','POST'])
def bridge_player():
    import dlna
    import relay_core
    if g.service_scope=='player-account' and not request.args:
        import ha_player
        import playlist_session
        request.max_content_length=1024
        data=request.get_json() if request.method=='POST' else {'action':'status'}
        if not isinstance(data,dict) or set(data)-{'action','value','id','revision'} or not isinstance(data.get('action'),str):
            abort(400)
        try:
            return ha_player.handle(g.ha_uid,g.ha_grant,data),200,{'Cache-Control':'private, no-store'}
        except (ValueError, PermissionError, playlist_session.Refused):
            abort(409)
        except relay_core.HDMIUnavailable as exc:
            return jsonify(error=str(exc),code='hdmiUnavailable'),424,{'Cache-Control':'private, no-store'}
        except (dlna.Error,OSError):
            abort(502)
    if g.service_scope not in ('bridge-player','bridge-shared') or request.args:
        abort(403)
    owner,bridge=g.bridge_owner,g.bridge_id
    body={'action':'status'}
    if request.method=='POST':
        request.max_content_length=512
        body=request.get_json()
        extra=('volume_up','volume_down','mute','unmute','cover') if g.service_scope=='bridge-shared' else ()
        if (not isinstance(body,dict) or set(body)!={'action','id','revision'} or
                body['action'] not in ('play','pause','next','previous','stop')+extra):
            abort(400)
    def allowed(device,key):
        with dlna.lock:
            # dispatch holds the player command lock. Check the live session,
            # even if discovery has refreshed or expired its device cache.
            q=player.current
            target=dlna.sessions.get(q['handle'],{}).get('device',{}) if q else {}
            return (target.get('id')==device and target.get('owner')==owner and target.get('relay')==bridge
                    and target.get('receiver')=='0'*32)
    peer=relay_core._peer
    online=bool(peer and peer[0]==bridge and relay_core.connected() and relay_core.accepts_bridge())
    if g.service_scope=='bridge-shared':
        return _shared_hdmi(bridge,owner,body,online),200,{'Cache-Control':'private, no-store'}
    result=dict(bridge=bridge,online=online,active=False)
    if online:
        player=current_app.extensions['dlna_queue']
        state=player.dispatch(owner,body,allowed=allowed)
        if state['active']:
            row=library_ui.data['files'].get(state['key'],{})
            result.update({k:state[k] for k in ('id','revision','state','title','time','duration','index','count')},
                          active=True,artist=row.get('trackArtist') or row.get('artist',''),album=row.get('album',''))
    elif request.method=='POST':
        abort(409)
    return jsonify(result),200,{'Cache-Control':'private, no-store'}

def _shared_hdmi(bridge, owner, body, online):
    """The public session reference never doubles as a playback credential."""
    import dlna
    import display_state as tv
    action=body['action']
    result=dict(bridge=bridge,online=online,active=False)
    player=current_app.extensions['dlna_queue']
    writing=action not in ('status','cover')
    if writing and not dlna.commands.acquire(timeout=2):
        abort(409)
    try:
        live=tv._live(owner,bridge) if online else None
        if not live:
            if action!='status':
                abort(409)
            return result
        key,ms,stamp,playing=live
        _,handle,uid,ids=key
        with dlna.lock:
            session=dlna.sessions.get(handle)
            if not session or session['device'].get('relay')!=bridge or session.get('key')!=ids[0]:
                abort(409)
            device=session['device']
            ref=_hash(handle+'\0'+ids[0])
            revision=session.get('ha_revision',0)
            q=player.current if session.get('autonomous') else None
            if session.get('autonomous') and (not q or q['handle']!=handle):
                abort(409)
            if q:
                revision=q['revision']
            if action!='status' and (body['id']!=ref or type(body['revision']) is not int or
                                     body['revision']!=revision):
                abort(409)
        if action=='cover':
            data=tv.cover(owner,bridge)
            latest=tv._live(owner,bridge)
            if not data or not latest or latest[0]!=key:
                abort(404)
            return current_app.response_class(data,mimetype='image/jpeg')
        if action=='status':
            import ha_player
            result['waveform']=ha_player.wave(ids[0],uid)
            with _lock:
                for grant in _read().values():
                    if grant['scope']=='player-account' and grant.get('owner')==uid and grant.get('palette'):
                        result.update(grant['palette'])
                        break
            row=library_ui.data['files'].get(ids[0],{})
            duration=session.get('duration') or row.get('seconds') or 0
            elapsed=ms/1000+(max(0,time.monotonic()-stamp) if playing else 0)
            result.update(tv._track(row),active=True,id=ref,revision=revision,
                          state='playing' if playing else 'paused',duration=duration,
                          time=min(elapsed,duration) if duration else elapsed)
            if device.get('batchVolume'):
                result.update(dlna.observed_sound(device))
            latest=tv._live(owner,bridge)
            if not latest or latest[0]!=key:
                return dict(bridge=bridge,online=online,active=False)
            return result
        if action in ('volume_up','volume_down','mute','unmute'):
            params={'volume_up':('volume','1'),'volume_down':('volume','-1'),
                    'mute':('mute','1'),'unmute':('mute','0')}
            op,value=params[action]
            if not device.get('batchVolume') or not device.get('rendering'):
                abort(409)
            dlna.sound(device,dict(action=op,value=value))
            return dict(ok=True)
        if not q:
            if action in ('next','previous'):
                if not session.get('ha_'+action):
                    abort(409)
                session['ha_skip']=(action,time.monotonic(),ids[0])
            else:
                dlna.control(dict(action=action,session=handle),player.resolve,uid)
            session['ha_revision']=revision+1
            return dict(ok=True)
        queue_command=dict(action=action,id=q['id'],revision=revision)
    except dlna.Error:
        abort(502)
    finally:
        if writing:
            dlna.commands.release()
    # dispatch acquires the command lock and checks the queue revision again.
    def same_queue(device_id,fid):
        return player.current is q and q['handle']==handle and q['device']==device_id and q['allowed'](device_id,fid)
    player.dispatch(uid,queue_command,allowed=same_queue)
    return dict(ok=True)
