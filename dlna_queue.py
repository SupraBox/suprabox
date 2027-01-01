"""One volatile DLNA queue per SupraBox process. No browser heartbeat required."""
import re
import secrets
import threading
import time

from flask import Blueprint, abort, current_app, jsonify, request
from werkzeug.exceptions import HTTPException

import access_policy
import accounts
import dlna
from upnp import PlayRefused
import library_ui
import module_policy

bp = Blueprint('dlna_queue', __name__)
URL = '/listen/dlna/queue'
INTERVAL = 1.5


@bp.record_once
def _register(state):
    for method in ('GET', 'POST'):
        access_policy.ROUTES[method, URL] = access_policy.ADMIN


def _web_permission(owner):
    # Keep only the session digest. Never retain a Flask request or raw cookie.
    sid = accounts._sid(accounts._raw())

    def allowed(device, key):
        with accounts._db() as db:
            row = db.execute("""SELECT provider FROM sessions JOIN users ON uid=id
                WHERE sid=? AND uid=? AND expires>? AND enabled=1 AND role='admin'""",
                (sid, owner, int(time.time()))).fetchone()
        return bool(row and (row[0] != 'local' or accounts.local_enabled()))
    return allowed


@bp.route(URL, methods=['GET', 'POST'])
def remote():
    user = accounts.current_user()
    if not user or user['role'] != 'admin':
        abort(403)
    body = request.get_json(silent=True) if request.method == 'POST' else {'action':'status'}
    try:
        result = current_app.extensions['dlna_queue'].dispatch(
            user['id'], body, allowed=_web_permission(user['id']))
    except dlna.relay_core.HDMIUnavailable as exc:
        return jsonify(error=str(exc),code='hdmiUnavailable'),424
    except PlayRefused as exc:
        return jsonify(error=str(exc),code='play701'),422
    return jsonify(result), 200, {'Cache-Control':'private, no-store'}


class Player:
    """Trusted delegates supply owner and a thread-safe allowed(device, file_id)."""
    def __init__(self, resolve):
        self.resolve = resolve
        self.current = None

    def mirror(self, uid):
        """Read a consistent personal queue without polling the receiver or exposing its handle."""
        q = self.current
        if not q or not q.get('personal') or q['owner'] != uid:
            return None
        if not dlna.commands.acquire(timeout=1):
            abort(409)
        try:
            if self.current is not q or not self._valid(q):
                abort(409)
            with dlna.lock:
                session = dlna.sessions.get(q['handle'])
                if not session:
                    abort(409)
                dev = session['device']
                receiver = dict(id=q['device'], name=q['name'], hdmi=dev.get('receiver')=='0'*32,
                                airplay=bool(dev.get('airplay')), batchVolume=bool(dev.get('batchVolume')))
            return dict(local=False, active=True, owner=None, name=q['name'], receiver=receiver,
                        revision=q['id']+'.'+str(q['revision']), index=q['index'],
                        playing=q['state'] in ('playing','starting'), position=int(q['position']*1000),
                        files=list(q['keys']))
        finally:
            dlna.commands.release()

    def mirror_command(self, uid, frame, data):
        verb, arg = data.get('verb'), data.get('arg')
        if verb == 'toggle':
            verb = 'pause' if frame['playing'] else 'play'
        if verb == 'clear':
            verb = 'stop'
        if verb not in ('play','pause','next','previous','stop','jump','seek'):
            abort(400)
        ident, rev = frame['revision'].split('.')
        body = dict(action=verb, id=ident, revision=int(rev))
        if verb == 'jump':
            body['index'] = arg
        if verb == 'seek':
            if type(arg) is not int or not 0 <= arg < 86400000:
                abort(400)
            body['time'] = arg // 1000
        # dispatch also checks owner, live grant and revision under the transport lock.
        self.dispatch(uid, body, allowed=lambda device,key: device==frame['receiver']['id'] and key in frame['files'])
        return {}

    def _valid(self, q):
        with dlna.lock:
            session = dlna.sessions.get(q['handle'])
            if not session or session['until'] <= time.monotonic():
                return False
        return module_policy.enabled('dlna') and q['allowed'](q['device'], q['keys'][q['index']])

    def _end(self, q):
        if self.current is q:
            self.current = None
        with dlna.lock:
            dlna.revoke(q['handle'])

    def _call(self, q, action, **args):
        return dlna.control(dict(action=action, session=q['handle'], **args), self.resolve, q['owner'], allowed=q['allowed'])

    def _loaded(self, q, data):
        q.update(handle=data['session'], output=data['output'], duration=data['duration'],
                 position=data.get('offset',0), state='starting', seen=False, since=time.monotonic())
        with dlna.lock:
            session = dlna.sessions.get(q['handle'])
            if not session:
                abort(409)
            session['autonomous'] = True
        if not self._valid(q):
            abort(403)

    def _load(self, q, index, resume_ms=0):
        key = q['keys'][index]
        if not q['allowed'](q['device'], key):
            abort(403)
        if tuple(library_ui.data['files'].get(key, {}).get('stamp', ())) != q['stamps'][index]:
            abort(409)
        q['index'] = index
        # Explicit source only: a delegated grant never implies access to another variant.
        data = self._call(q, 'load', device=q['device'], key=key, profile='auto', selection='manual', resumeMs=resume_ms)
        self._loaded(q, data)

    def _tick(self, q):
        if not self._valid(q):
            self._end(q)
            return
        index=q['index']+1
        key=q['keys'][index] if index<len(q['keys']) else ''
        if key and (not q['allowed'](q['device'],key) or
                    tuple(library_ui.data['files'].get(key,{}).get('stamp',()))!=q['stamps'][index]):
            key=''
        try:
            info = self._call(q, 'status',nextKey=key)
        except dlna.relay_core.StatusTimeout:
            if q.get('missed_status') or not self._valid(q):
                raise
            q['missed_status'] = True
            return
        q.pop('missed_status', None)
        if info.get('advanced'):
            q['index']=index
            self._loaded(q,info)
            q['revision']+=1
        if info.get('fallback'):
            info = self._call(q, 'fallback')
            if info.get('session'):
                self._loaded(q, info)
                q['revision'] += 1
                return
        if info.get('starting'):
            return
        state = info.get('state')
        if state in ('PLAYING','PAUSED_PLAYBACK'):
            q.update(state='playing' if state=='PLAYING' else 'paused', seen=True)
            if info.get('time') is not None:
                q['position'] = info['time']
            q['duration'] = info.get('duration') or q['duration']
        elif state in ('STOPPED','NO_MEDIA_PRESENT') and q['seen']:
            if q['index']+1 == len(q['keys']):
                self._end(q)
            else:
                self._load(q, q['index']+1)
                q['revision'] += 1
        elif time.monotonic()-q['since'] > 20:
            raise dlna.Error('Récepteur indisponible.')

    def _watch(self, q):
        while True:
            time.sleep(INTERVAL)
            with dlna.commands:
                if self.current is not q:
                    return
                try:
                    self._tick(q)
                except Exception:
                    # Fail closed on loss of the renderer, authorization or source.
                    self._end(q)
                    return

    def _start(self, owner, body, allowed, start_index=0, replace=None):
        device, keys = body.get('device'), body.get('keys')
        if (set(body) != {'action','device','keys'} or not isinstance(device,str)
                or not isinstance(keys,list) or not 1 <= len(keys) <= 500
                or type(start_index) is not int or not 0<=start_index<len(keys)
                or any(not isinstance(k,str) or not re.fullmatch('[a-f0-9]{32}',k) for k in keys)):
            abort(400)
        with dlna.lock:
            dlna.purge()
            target = dlna.devices.get(device)
            if not target or target['owner'] != owner:
                abort(404)
            previous=self.current
            if replace is not None:
                if (not previous or previous['owner']!=owner or previous['device']!=device
                        or (previous['id'],previous['revision'])!=replace
                        or set(dlna.sessions)!={previous['handle']}):
                    abort(409)
            elif previous or dlna.sessions:
                abort(409)
        if not all(allowed(device, key) for key in dict.fromkeys(keys)):
            abort(403)
        dlna.check_transport()
        stamps = []
        for key in keys:
            row = library_ui.data['files'].get(key)
            if not row or row.get('root') not in ('archive','library'):
                abort(404)
            stamps.append(tuple(row['stamp']))
        q = dict(owner=owner, device=device, name=target['name'], keys=tuple(keys),
                 stamps=stamps, allowed=allowed, id=secrets.token_hex(16), revision=1, handle=None)
        if previous:
            if not self._valid(previous):
                abort(409)
            self._call(previous,'stop')
            self._end(previous)
        try:
            self._load(q, start_index)
            self.current = q
            threading.Thread(target=self._watch,args=(q,),daemon=True,name='dlna-queue').start()
        except Exception:
            self._end(q)
            raise
        return q

    def transfer(self, owner, expected, destination, allowed):
        """Switch a delegated queue under the same lock as its background worker."""
        if not dlna.commands.acquire(timeout=2):
            abort(409)
        try:
            q=self.current
            if (not q or q['owner']!=owner or q['id']!=expected['id']
                    or q['revision']!=expected['revision'] or not self._valid(q)):
                abort(409)
            with dlna.lock:
                target=dlna.devices.get(destination)
                if not target or target['owner']!=owner or target['until']<=time.monotonic():
                    abort(404)
            if not all(allowed(destination,f) for f in set(q['keys'])):
                abort(403)
            resume=max(0,int(q['position']*1000))
            self._call(q,'stop')
            try:
                q.update(device=destination,name=target['name'],handle=None,allowed=allowed)
                self._load(q,q['index'],resume)
                q['revision']+=1
            except Exception:
                self._end(q)
                raise
        finally:
            dlna.commands.release()

    def dispatch(self, owner, body, *, allowed, start_index=0, replace=None, personal=False):
        """Use from Flask or a trusted adapter. Never pass a browser-supplied owner."""
        if not module_policy.enabled('dlna'):
            abort(403)
        if not owner or not isinstance(body,dict) or not isinstance(body.get('action'),str):
            abort(400)
        action = body['action']
        if not dlna.commands.acquire(timeout=2):
            abort(409)
        try:
            q = self.current
            if action == 'start':
                q = self._start(owner, body, allowed, start_index, replace)
                q["personal"] = personal
            elif not q or q['owner'] != owner:
                if action == 'status':
                    return {'active':False}
                abort(404)
            elif not allowed(q['device'],q['keys'][q['index']]):
                abort(403)
            elif not self._valid(q):
                self._end(q)
                return {'active':False}
            elif action != 'status':
                if action not in ('pause','play','seek','next','previous','jump','stop'):
                    abort(400)
                if (body.get('id') != q['id'] or type(body.get('revision')) is not int
                        or body['revision'] != q['revision']):
                    abort(409)
                if action == 'seek' and (type(body.get('time')) is not int or
                                         not 0 <= body['time'] < q['duration']):
                    abort(400)
                if action in ('next','previous','jump'):
                    index = q['index']+(1 if action=='next' else -1)
                    if action=='jump':
                        index=body.get('index')
                    if type(index) is not int or not 0 <= index < len(q['keys']):
                        abort(400)
                    if not allowed(q['device'],q['keys'][index]):
                        abort(403)
                try:
                    if action == 'stop':
                        self._call(q, 'stop')
                        self._end(q)
                        return {'active':False}
                    if action in ('next','previous','jump'):
                        self._load(q,index)
                    elif action == 'seek':
                        result = self._call(q,'seek',time=body['time'])
                        q['position'] = result['time']
                        if result.get('starting'):
                            q.update(state='starting', seen=False, since=time.monotonic())
                    else:
                        result=self._call(q,action)
                        q['position']=result.get('time',q['position'])
                        q['state'] = 'paused' if action=='pause' else 'playing'
                        if result.get('starting'):
                            q.update(state='starting', seen=False, since=time.monotonic())
                    q['revision'] += 1
                except PlayRefused:
                    self._end(q)
                    raise
                except dlna.relay_core.HDMIUnavailable:
                    raise
                except dlna.Error:
                    if action not in ('next','previous','jump','stop'):
                        abort(422)
                    self._end(q)
                    raise
                except Exception:
                    self._end(q)
                    raise
            return dict(active=True,personal=q.get("personal",False),id=q['id'],revision=q['revision'],device=q['device'],
                        name=q['name'],state=q['state'],index=q['index'],count=len(q['keys']),
                        title=library_ui.data['files'].get(q['keys'][q['index']],{}).get('title',''),
                        key=q['keys'][q['index']],time=q['position'],duration=q['duration'],output=q['output'])
        except (HTTPException,PlayRefused,dlna.relay_core.HDMIUnavailable):
            raise
        except Exception:
            abort(502)
        finally:
            dlna.commands.release()
