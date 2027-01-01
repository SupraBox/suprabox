"""One authoritative local-library queue per account. Called under browser_remote._lock."""
import re
import secrets
import threading
import time
from flask import abort, Response

_rooms = {}
_stream = threading.BoundedSemaphore(1)  # Keep at least three Waitress workers available.
_changed = threading.Condition()


def notify(room):
    with _changed:
        room['event'] = secrets.token_hex(8)
        _changed.notify_all()


def events(room, cursor):
    # Invalidation only. All content is read by a fresh authenticated request.
    if not _stream.acquire(False):
        return Response(status=204)
    deadline=time.monotonic()+15
    def stream():
        yield ': connected\n\n'
        with _changed:
            _changed.wait_for(lambda: room.get('event')!=cursor, max(0,deadline-time.monotonic()))
        yield 'data: refresh\n\n'
    response=Response(stream(),mimetype='text/event-stream',headers={'Cache-Control':'no-store','X-Accel-Buffering':'no'})
    response.call_on_close(_stream.release)
    return response


def checkpoint(uid, room, now, force=False):
    import session_store
    if room.get('files') and (force or now-room.get('saved',-100)>6):
        session_store.save(uid,room['files'],room['index'],room['position'])
        room['saved']=now
        room['savedPosition']=room['position']


def replace(room, **values):
    room.update(values,revision=secrets.token_hex(12),commands=[])
    notify(room)


def get(uid, devices, now):
    if uid not in _rooms:
        import session_store
        entry=session_store.read(uid)
        room=_rooms[uid]={}
        replace(room,owner=None,playing=False,name='',**(entry or dict(files=[],index=0,position=0)))
    room=_rooms[uid]
    if room['owner'] and room['owner'] not in devices:
        replace(room,owner=None,playing=False,name='')
        checkpoint(uid,room,now,True)
    return room


def files_ok(files):
    return isinstance(files,list) and 1<=len(files)<=500 and all(
        isinstance(f,str) and re.fullmatch('[a-f0-9]{32}',f) for f in files)


def control(room, data, key, devices, now):
    if data.get('revision')!=room['revision']:
        abort(409)
    verb,arg=data.get('verb'),data.get('arg')
    if verb=='clear' and not room['owner']:
        clear(devices[key]['uid'],room)
        return {}
    if not room['owner'] or key==room['owner'] or len(room['commands'])>=8:
        abort(409)
    if verb in ('toggle','previous','next','shuffle','clear','stop'):
        if arg is not None: abort(400)
    elif verb=='seek':
        if type(arg)!=int or not 0<=arg<86400000: abort(400)
    elif verb in ('jump','remove','move'):
        indexes=arg if verb=='move' else [arg]
        if not isinstance(indexes,list) or len(indexes)!=(2 if verb=='move' else 1) or not all(type(i)==int and 0<=i<len(room['files']) for i in indexes): abort(400)
    elif verb=='append':
        if not files_ok(arg) or len(arg)+len(room['files'])>500: abort(400)
    else:
        abort(400)
    room['commands'].append((now+8,key,dict(verb=verb,arg=arg)))
    notify(room)
    return {}


def clear(uid, room):
    import session_store
    session_store.clear(uid)
    replace(room,owner=None,files=[],index=0,position=0,name='',playing=False)


def pulse(uid, room, data, key, devices, now):
    d=devices[key]
    version=d['version']
    item=d.get('track')
    owner=room['owner']
    playing=bool(item and item['playing'])
    # A passive restore may only occupy the exact abandoned queue it saw.
    # A concurrent play, edit or explicit transfer always takes priority.
    restore=(not owner and not playing and not room['playing'] and room['files']
             and data.get('restore')==room['revision'] and d.get('index')==room['index']
             and len(d.get('files',()))==len(room['files']))
    if data.get('clear') is True and owner==key and not version:
        clear(uid,room)
    elif version and not data.get('receiving') and (restore or owner==key or data.get('claim') is True or
             (not owner and (playing or not room['files']))):
        if owner and owner!=key and owner in devices:
            devices[owner]['stop']=now+20
        name=data.get('output') or d['name']
        if not isinstance(name,str) or len(name)>200: abort(400)
        changed=(key!=owner or room.get('version')!=version or room['playing']!=playing or name!=room['name'])
        output_id=data.get('outputId')
        if output_id is not None and (not isinstance(output_id,str) or len(output_id)>64):
            abort(400)
        room.update(position=d['position'],stamp=now,outputId=output_id or None)
        if changed:
            replace(room,owner=key,name=name,version=version,files=d['files'],index=d['index'],playing=playing)
        if changed or playing or room.get('savedPosition')!=d['position']:
            checkpoint(uid,room,now,changed)
    elif not version and owner==key and not data.get('receiving'):
        replace(room,owner=None,playing=False,name='')
        checkpoint(uid,room,now,True)
    local=room['owner']==key
    result=dict(local=local,revision=room['revision'],event=room['event'],active=bool(room['files']),
                owner=room['owner'],playing=room['playing'],name=room['name'],index=room['index'],
                position=room['position']+(int((now-room['stamp'])*1000) if room['playing'] else 0))
    if local:
        result['commands']=[cmd for expiry,actor,cmd in room['commands'] if expiry>now and actor in devices]
        room['commands']=[]
    return result
