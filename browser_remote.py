"""Ephemeral opt-in browser controls for one SupraBox process."""
import secrets
import threading
import time

from flask import current_app, Blueprint, abort, jsonify, request
import accounts
import shared_session as shared

bp = Blueprint('browser_remote', __name__)
PRESENCE = 20
# Hidden browser tabs can batch timers once per minute during DLNA playback.
DLNA_PRESENCE = 90
COMMAND = 8
_lock = threading.Lock()
_outputs = {}


@bp.record_once
def _register_policy(state):
    import access_policy
    access_policy.register_browser_remote()


def _id():
    return secrets.token_urlsafe(24)


def _sessions(uid):
    with accounts._db() as db:
        return {r['sid'] for r in db.execute(
            'SELECT sid,provider FROM sessions WHERE uid=? AND expires>?', (uid, int(time.time())))
            if r['provider'] != 'local' or accounts.local_enabled()}


def _clean(uid, sessions, now):
    for key, output in list(_outputs.items()):
        if output['until'] <= now or (output['uid'] == uid and output['sid'] not in sessions):
            del _outputs[key]
            continue
        cmd = output['command']
        if cmd and output['uid'] == uid:
            if cmd['sender'] not in sessions:
                output['command'] = None
            elif cmd['until'] <= now and not cmd['result']:
                cmd['result'] = 'expired'


def _state(data):
    state = data.get('state')
    if state not in ('playing','paused','empty','unavailable'):
        abort(400)
    return state


@bp.post('/api/player/browsers')
def remote():
    user = accounts.current_user()
    if not user:
        abort(401)
    if not accounts.check_csrf():
        abort(403)
    request.max_content_length = 32768
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    uid = user['id']
    if data.get('action') in ('haKeys','haPair','haRevoke','haAlbums','haPalette'):
        import service_api
        return service_api.personal_key(uid,data)
    sid = accounts._sid(accounts._raw())
    # Never wait for the renderer while holding the browser registry lock.
    action = data.get('action')
    player = current_app.extensions.get('dlna_queue')
    frame = (player.mirror(uid) if player and data.get('shared') is True
             and action in ('presence','sessionTracks','sessionCommand') else None)
    with _lock:
        sessions = _sessions(uid)
        if sid not in sessions:
            abort(401)
        now = time.monotonic()
        _clean(uid, sessions, now)
        for key,d in list(_devices.items()):
            if d['until']<=now or (d['uid']==uid and d['sid'] not in sessions):
                del _devices[key]
        action=data.get('action')
        if action in ('presence','sessionTracks','sessionCommand','events') and data.get('shared') is True:
            room=shared.get(uid,_devices,now)
        else:
            room=None
        if room is not None and action!='presence':
            key=data.get('id')
            device=_devices.get(key) if isinstance(key,str) else None
            if not device or device['uid']!=uid or device['sid']!=sid or device['lease']!=data.get('lease'):
                abort(404)
            if action=='events':
                return shared.events(room,data.get('cursor'))
            if frame:
                if data.get('revision') != frame['revision']:
                    abort(409)
                requested = frame['files']
            elif action=='sessionCommand':
                result=shared.control(room,data,key,_devices,now)
            else:
                if data.get('revision')!=room['revision'] or not room['files']:abort(409)
                requested=list(room['files'])
        elif data.get('action') in ('arrive','leave','presence','offer','take','started','release'):
            result = _handoff(data, uid, sid, now)
            if frame:
                # A personal server queue supersedes stale web ownership. Never
                # publish its tracks as a browser offer or restore them locally.
                if room['owner'] or room['files']:
                    shared.replace(room,owner=None,files=[],index=0,position=0,name='',playing=False,outputId=None)
                frame.pop('files')
                result.update(room=frame,peers=[],stop=False)
            elif room is not None:
                result['room']=shared.pulse(uid,room,data,data['id'],_devices,now)
                if result['room']['local'] and data.get('output') and result['room']['active']:
                    _devices[data['id']]['until']=now+DLNA_PRESENCE
            if action=='leave' and uid in shared._rooms:
                shared.get(uid,_devices,now)
        else:
            result = _dispatch(data, uid, sid, now)
    if frame and action=='sessionCommand':
        result = player.mirror_command(uid,frame,data)
    if action=='sessionTracks' and room is not None:
        import session_catalog
        result=dict(tracks=session_catalog.resolve(requested))
    response = jsonify(result)
    response.cache_control.no_store = True
    return response


def _dispatch(data, uid, sid, now):
    action = data.get('action')
    if action == 'list':
        return dict(outputs=[dict(id=k, name=o['name'], state=o['state'])
                             for k,o in _outputs.items() if o['uid']==uid])
    if action == 'share':
        name = data.get('name')
        if not isinstance(name,str) or not name.isprintable() or not 1 <= len(name.strip()) <= 48:
            abort(400)
        if sum(o['uid']==uid for o in _outputs.values()) >= 12:
            abort(429)
        key, lease, ticket = _id(), _id(), _id()
        _outputs[key] = dict(uid=uid, sid=sid, lease=lease, ticket=ticket, name=name.strip(),
                             state=_state(data), until=now+PRESENCE, command=None)
        return dict(id=key, lease=lease, ticket=ticket)

    key = data.get('id')
    output = _outputs.get(key) if isinstance(key,str) else None
    if not output or output['uid'] != uid:
        abort(404)
    cmd = output['command']
    if action == 'resume':
        if output['sid'] != sid or data.get('ticket') != output['ticket']:
            abort(404)
        output.update(state=_state(data), lease=_id(), ticket=_id(), until=now+PRESENCE)
        if cmd and not cmd['result']:
            cmd['result'] = 'expired'
        return dict(id=key, lease=output['lease'], ticket=output['ticket'], name=output['name'])
    if action == 'command':
        verb = data.get('verb')
        if verb not in ('play','pause','next','previous'):
            abort(400)
        if cmd and not cmd['result']:
            abort(409)
        receipt = _id()
        output['command'] = dict(sender=sid, receipt=receipt, verb=verb, until=now+COMMAND,
                                 sent=False, result=None)
        return dict(receipt=receipt)
    if action == 'result':
        if not cmd or cmd['sender'] != sid or data.get('receipt') != cmd['receipt']:
            abort(404)
        return dict(result=cmd['result'] or 'pending')

    # The session alone does not distinguish tabs using the same cookie.
    if sid != output['sid'] or data.get('lease') != output['lease']:
        abort(404)
    if action == 'close':
        del _outputs[key]
        return {}
    if action == 'poll':
        output.update(state=_state(data), until=now+PRESENCE)
        if cmd and not cmd['sent'] and not cmd['result']:
            cmd['sent'] = True
            extra={k:cmd[k] for k in ('files','index','position')} if cmd['verb']=='queue' else {}
            return dict(verb=cmd['verb'],receipt=cmd['receipt'],remainingMs=int((cmd['until']-now)*1000),**extra)
        return {}
    if action == 'ack':
        if not cmd or not cmd['sent'] or cmd['result'] or data.get('receipt') != cmd['receipt']:
            abort(409)
        if data.get('result') not in ('ok','gesture','unavailable','failed'):
            abort(400)
        output['state'] = _state(data)
        cmd['result'] = data['result']
        return {}
    abort(400)


# Presence is separate from the opt-in remote. A peer can offer playback,
# never force it. Keep only library IDs in memory until the next heartbeats.
_devices = {}


def _handoff(data, uid, sid, now):
    import re
    action = data['action']
    if action == 'arrive':
        if sum(d['uid'] == uid for d in _devices.values()) >= 20:
            abort(429)
        key = _id()
        device = _devices[key] = dict(uid=uid, sid=sid, lease=_id(), until=now+PRESENCE,
                                      name='', version=None, offer=None, claim=None, stop=None)
        return dict(id=key, lease=device['lease'])
    key = data.get('id')
    d = _devices.get(key) if isinstance(key, str) else None
    if not d or d['uid'] != uid or d['sid'] != sid or d['lease'] != data.get('lease'):
        abort(404)
    if action == 'leave':
        del _devices[key]
        return {}
    if action == 'presence':
        name = data.get('name')
        if not isinstance(name, str) or not name.isprintable() or not 1 <= len(name.strip()) <= 48:
            abort(400)
        version = data.get('version')
        if version is not None:
            pos = data.get('position')
            if not isinstance(version,str) or not re.fullmatch('[a-f0-9]{32}',version) or type(pos)!=int or not 0<=pos<86400000:
                abort(400)
            if version != d['version']:
                files, index = data.get('files'), data.get('index')
                if (not isinstance(files,list) or not 1<=len(files)<=500 or type(index)!=int or
                    not 0<=index<len(files) or not all(isinstance(f,str) and re.fullmatch('[a-f0-9]{32}',f) for f in files)):
                    abort(400)
                d.update(files=files,index=index)
            d.update(position=pos,stamp=now)
        else:
            d.pop('files',None)
        if version != d['version']:
            d.update(claim=None,stop=None)
        item=data.get('track')
        if item is not None:
            if (not isinstance(item,dict) or set(item)!={'title','artist','duration','position','playing'}
                or any(not isinstance(item[k],str) or len(item[k])>240 for k in ('title','artist'))
                or any(type(item[k])!=int or not 0<=item[k]<=86400000 for k in ('duration','position'))
                or type(item['playing'])!=bool):
                abort(400)
        # A browser presence alone never grants HA playback on this tab.
        web_id=data.get('webId')
        output=_outputs.get(web_id) if isinstance(web_id,str) else None
        if not (output and output['uid']==uid and output['sid']==sid
                and output['lease']==data.get('webLease') and output['until']>now):
            web_id=None
        d.update(web_id=web_id,bound_output=data.get('boundOutput') is True)
        d.update(name=name.strip(),version=version,until=now+PRESENCE,track=item)
        peers=[]
        for k, other in _devices.items():
            if k==key or other['uid']!=uid or not other['name']:
                continue
            offer = d['offer']
            peers.append(dict(id=k,name=other['name'],version=other['version'],track=other.get('track'),
                              offerId=offer[3] if offer and offer[:2]==(k,other['version']) and offer[2]>now else None,
                              invited=bool(other['version'] and offer and offer[:2]==(k,other['version']) and offer[2]>now)))
        stop=d['stop']
        return dict(peers=peers,stop=bool(stop and stop>now))
    peer = data.get('peer')
    receipt=d.get('receipt')
    if (action=='started' and receipt and receipt[0]>now and
            receipt[1:]==(peer,data.get('version'),data.get('token'))):
        return {}
    other = _devices.get(peer) if isinstance(peer,str) else None
    if not other or other['uid']!=uid or peer==key:
        abort(404)
    if action=='offer':
        if not d['version'] or data.get('version')!=d['version']:
            abort(409)
        other['offer']=(key,d['version'],now+30,_id())
        return {}
    if not other['version'] or other['version']!=data.get('version') or other['stop']:
        abort(409)
    if action=='take':
        if other['claim'] and other['claim'][2]>now:
            abort(409)
        token=_id()
        other['claim']=(key,token,now+12)
        return dict(files=other['files'],index=other['index'],token=token,
                    position=other['position']+(int((now-other['stamp'])*1000) if (other.get('track') or {}).get('playing',True) else 0))
    if action in ('started','release'):
        claim=other['claim']
        if not claim or claim[2]<=now or claim[:2]!=(key,data.get('token')):
            abort(409)
        if action=='release':
            other['claim']=None
            return {}
        d['receipt']=(now+PRESENCE,peer,other['version'],claim[1])
        other.update(stop=now+PRESENCE,claim=None)
        d['offer']=None
        return {}
    abort(400)
