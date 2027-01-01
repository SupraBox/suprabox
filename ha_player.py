"""One application grant per SupraBox account. No browser cookie or media URL."""
import hashlib
import io
from PIL import Image, ImageOps
import json
import subprocess
import secrets
import threading
import time
from flask import abort, current_app, g

import accounts
import browser_remote as web
import catalog
import display_state as tv
import dlna
import library_ui
import module_policy
import personal_access
import playback
import playlist_session
import playlist_ui
import shared_session as shared

_selected = {}
_guard = threading.Lock()
_scanned = {}


def account(uid):
    with accounts._db() as db:
        row = db.execute("SELECT username,issuer FROM users WHERE id=? AND enabled=1",(uid,)).fetchone()
    if not row or (not row['issuer'] and not accounts.local_enabled()):
        abort(403)
    return row['username']


def identity(uid):
    return 'account-' + personal_access._key(uid)


def _grant(uid, grant, albums=False):
    import service_api
    with service_api._lock:
        item = service_api._read().get(grant,{})
    return item.get('scope')=='player-account' and item.get('owner')==uid and (not albums or item.get('albums') is True)


def _playlists(uid, selected=None):
    if not module_policy.enabled('playlists'):
        return []
    actor = personal_access._key(uid)
    g.playlist_scope = dict(actor=actor,accountKey=actor,profileIds=['local'])
    with playlist_ui.database() as (db,key):
        rows = db.execute('SELECT id,rev,body,created FROM drafts WHERE actor=? AND saved=1 ORDER BY created DESC',(key,)).fetchall()
    result = []
    for key,rev,body,created in rows:
        opts, draft = json.loads(body)
        ref = f'{key}.{rev}'
        if selected is None:
            result.append(dict(id=ref,title=opts.get('title') or draft['name'],count=len(draft['tracks'])))
        elif selected == ref:
            ids = opts['profileIds']
            if ids!=['local']:
                if len(ids)!=1 or not playlist_session.scheduled_owner(actor,ids[0]):
                    abort(403)
                g.playlist_scope['profileIds'] = ids
            draft = playlist_ui.checked(body,playlist_ui.local_inventory(indexed=True),created)
            return [row['fileId'] for row in draft['tracks']]
    if selected is not None:
        abort(409)
    return result


def discover(uid):
    # Discovery runs outside the status request. A stalled renderer must not block HA.
    with _guard:
        now = time.monotonic()
        last,had_bridge=_scanned.get(uid,(-1000,False))
        connected=dlna.relay_core.with_hdmi() and dlna.relay_core.connected()
        if now-last<300 and not (connected and not had_bridge):
            return
        if not dlna.discovery.acquire(False):
            return
        _scanned[uid] = (now,connected)
    def run():
        try:
            epoch = dlna._epoch
            found,_,_ = dlna._discover(uid,None)
            with dlna.lock:
                if epoch!=dlna._epoch or not module_policy.enabled('dlna'):
                    return
                dlna.purge()
                for dev in found:
                    key = next((k for k,d in dlna.devices.items() if d['owner']==uid
                                and d['control']==dev['control']),None)
                    if key is None and len(dlna.devices)<64:
                        key = secrets.token_urlsafe(24)
                        dlna.devices[key]=dict(dev,owner=uid,id=key,until=time.monotonic()+86400)
        except (dlna.Error,OSError,ValueError):
            pass
        finally:
            dlna.discovery.release()
    threading.Thread(target=run,daemon=True,name='ha-discover').start()


def _outputs(uid):
    now = time.monotonic()
    with web._lock:
        web._clean(uid,web._sessions(uid),now)
        choices = [('Web · '+v['name'],k,None) for k,v in web._outputs.items()
                   if v['uid']==uid and v['until']>now]
    if module_policy.enabled('dlna'):
        if not any(s['device']['owner']==uid for s in list(dlna.sessions.values())):
            discover(uid)
        with dlna.lock:
            for k,v in dlna.devices.items():
                if v['owner']==uid and v['until']>now:
                    kind = 'HDMI' if v.get('receiver')=='0'*32 else 'AirPlay' if v.get('airplay') else 'DLNA'
                    label = v['name'].removeprefix(kind+' · ')
                    choices.append((kind+' · '+label,k,v))
    result = {}
    for label,key,device in choices:
        name = label[:96]
        if name in result:
            name += ' · '+hashlib.sha256(key.encode()).hexdigest()[:6]
        result[name]=(key,device)
    return result


def _room(uid):
    with web._lock:
        room = shared._rooms.get(uid)
        if not room or not room.get('owner') or not room.get('files'):
            return None
        peer = web._devices.get(room['owner'])
        if (not peer or peer['uid']!=uid or peer['until']<=time.monotonic()
                or peer['sid'] not in web._sessions(uid)):
            return None
        web_id=peer.get('web_id')
        if not room.get('outputId'):
            output=web._outputs.get(web_id)
            if (not output or output['uid']!=uid or output['sid']!=peer['sid']
                    or output['until']<=time.monotonic() or output['state']=='unavailable'):
                return None
        return dict(room,web_id=web_id)


def _target(uid, grant, choices, q, room):
    current = q['device'] if q else (room or {}).get('outputId')
    with _guard:
        preference = _selected.get(grant)
    if room and room['playing'] and not current:
        # A local web session can only be labelled as a web output, never HDMI.
        return next((label for label,(ident,dev) in choices.items()
                     if dev is None and ident==preference==room.get('web_id')),None)
    for key in ((current,) if current else (preference,)):
        for label,(ident,_) in choices.items():
            if ident == key:
                return label
    if current or preference or (room and room['playing']):
        return None
    return next((k for k in choices if k.startswith('HDMI · ')),None)


def _web_command(uid,key,files,index,position):
    with web._lock:
        now=time.monotonic()
        web._clean(uid,web._sessions(uid),now)
        out=web._outputs.get(key)
        if not out or out['uid']!=uid or out['state']=='unavailable':
            abort(409)
        # A browser must be explicitly shared, alive and owned by this account.
        web._dispatch(dict(action='command',id=key,verb='play'),uid,out['sid'],now)
        out['command'].update(verb='queue',files=files,index=index,position=position)


def _room_command(uid, room, verb, arg=None):
    with web._lock:
        live=shared._rooms.get(uid)
        if not live or live['revision']!=room['revision'] or live['commands']:
            abort(409)
        cmd=dict(verb=verb,arg=arg)
        if verb!='destination':
            peer=web._devices.get(room['owner'])
            if not peer or not peer.get('bound_output') or live.get('outputId')!=room.get('outputId'):
                abort(409)
            if room.get('outputId'):
                cmd['castId']=room['outputId']
            else:
                if not room.get('web_id') or room['web_id']!=peer.get('web_id'):
                    abort(409)
                cmd['webId']=room['web_id']
        live['commands'].append((time.monotonic()+5,room['owner'],cmd))
        shared.notify(live)


_worker = threading.BoundedSemaphore(1)


def _fill_wave(path, uid):
    try:
        playback._peaks(path,uid)
    except (OSError,ValueError,subprocess.SubprocessError):
        pass
    finally:
        _worker.release()


def _describe(files,index,uid):
    data = library_ui.data['files']
    track = data.get(files[index],{})
    details = tv._track(track)
    # Only a bounded window is sent to HA, never catalogue IDs or file paths.
    start=max(0,min(index-4,len(files)-32))
    rows=[]
    for i,fid in enumerate(files[start:start+32],start):
        entry=tv._track(data.get(fid,{}))
        rows.append(dict(title=entry['title'],artist=entry['artist'],index=i,
                         duration=data.get(fid,{}).get('seconds') or 0))
    details.update(index=index,count=len(files),queue=rows,duration=track.get('seconds') or 0)
    details['waveform']=wave(files[index],uid)
    return details


def wave(fid,uid):
    item=tv._file(fid)
    if item:
        f,path=item
        with playback._wave_lock:
            peaks=list(playback._waves.get((uid,path,tuple(f['stamp'])),()))
        if not peaks and _worker.acquire(False):
            threading.Thread(target=_fill_wave,args=(path,uid),daemon=True,name='ha-wave').start()
        return peaks
    return []


def _playlist_cover(uid,grant,ref):
    if not isinstance(ref,str) or len(ref)>128:
        abort(400)
    # Resolve the current saved revision with exactly the playback checks.
    files=_playlists(uid,ref)
    seen=set()
    images=[]
    for fid in files[:64]:
        row=library_ui.data['files'].get(fid,{})
        album=row.get('release') or (row.get('artist'),row.get('album') or fid)
        if album in seen:
            continue
        seen.add(album)
        item=tv._file(fid)
        if item:
            try:
                data,_=catalog.cached_thumbnail(item[0])
                with Image.open(io.BytesIO(data)) as img:
                    images.append(ImageOps.fit(img.convert('RGB'),(156,156)))
            except (ValueError,OSError,TypeError):
                pass
        if len(images)==3 or len(seen)>=8:
            break
    if not images:
        abort(404)
    cover=Image.new('RGB',(232,208),'#202326')
    for i,img in reversed(list(enumerate(images))):
        tile=img.convert('RGBA').rotate(11*i-6,expand=True,resample=Image.Resampling.BICUBIC)
        cover.paste(tile,(62-i*23-tile.width//2+78,104-tile.height//2),tile)
    out=io.BytesIO()
    cover.save(out,'JPEG',quality=90)
    if not _grant(uid,grant):
        abort(403)
    return current_app.response_class(out.getvalue(),mimetype='image/jpeg')



def _skip_hdmi(uid, device_id, fid, action):
    # Deliver through the cast session's regular status poll. Never enqueue
    # a second skip via browser presence when the response is delayed.
    live=tv._hdmi(uid)
    if not live or live[0][3][0]!=fid:
        abort(409)
    with dlna.lock:
        session=dlna.sessions.get(live[0][1])
        if (not session or session.get('autonomous') or session.get('revoked')
                or session['device']['id']!=device_id or session['device']['owner']!=uid
                or session['key']!=fid or not session.get('ha_'+action)):
            abort(409)
        now=time.monotonic()
        if session.get('ha_skip') and now-session['ha_skip'][1]<5:
            abort(409)
        session['ha_skip']=(action,now,fid)
        session['ha_revision']=session.get('ha_revision',0)+1


def _art_id(grant, fid):
    stamp=library_ui.data['files'].get(fid,{}).get('stamp')
    return hashlib.sha256(f'{grant}|{fid}|{stamp}'.encode()).hexdigest()[:32]


def _tracks(card):
    # The same occurrence can exist as FLAC and Opus. Never concatenate editions.
    tracks={}
    for f in sorted(card['files'],key=catalog.position):
        if (f.get('root') not in ('archive','library') or f.get('codec') not in ('FLAC','Opus','MP3')
                or f.get('editionId')!=card.get('referenceEditionId')):
            continue
        key=f.get('occurrenceId') or f['id']
        if key not in tracks or f['codec']=='FLAC':
            tracks[key]=f
    return list(tracks.values())


_album_cache=None


def _album_index(cards):
    # Reuse the sorted catalogue for all 24 thumbnails, invalidate on index swap.
    global _album_cache
    with _guard:
        if _album_cache is None or _album_cache[0] is not cards:
            def label(c):
                return ' · '.join(filter(None,(tv._text(c.get('album')),tv._text(c.get('artist'))))) or 'Album'
            rows=sorted(((label(c),c) for c in cards.values()),key=lambda row:row[0].casefold())
            _album_cache=(cards,rows)
        return _album_cache[1]


def _albums(grant,action,value):
    if not g.ha_albums:
        abort(403)
    if not isinstance(value,str) or len(value)>150:
        abort(400)
    lib=library_ui
    cards=lib.albums
    if lib.state.get('busy') or lib.data.get('partial'):
        abort(409)
    index=_album_index(cards)
    def ref(i,card):
        data=f"{grant}|{card['id']}|{card.get('referenceEditionId')}|{lib.data.get('time')}"
        return f'{i}.'+hashlib.sha256(data.encode()).hexdigest()[:32]
    if action=='browse' and value.startswith('page:'):
        _,offset,query=value.split(':',2)
        if not offset.isdecimal() or len(offset)>7 or len(query)>80:
            abort(400)
        offset=int(offset)
        needle=query.casefold()
        rows=[]
        more=None
        for i in range(offset,len(index)):
            label,card=index[i]
            if needle not in label.casefold():
                continue
            if len(rows)==24:
                more=f'page:{i}:{query}'
                break
            rows.append(dict(title=label,id=ref(i,card)))
        if cards is not lib.albums or lib.state.get('busy'):
            abort(409)
        return dict(title='Albums',items=rows,more=more)
    prefix=value.partition('.')[0]
    if not prefix.isdecimal() or len(prefix)>7 or int(prefix)>=len(index):
        abort(404)
    label,card=index[int(prefix)]
    if ref(int(prefix),card)!=value:
        abort(404)
    tracks=_tracks(card)
    if not tracks or cards is not lib.albums or lib.state.get('busy'):
        abort(409)
    if action=='browse':
        return dict(title=label,tracks=[dict(title=tv._text(f.get('title')),
                    duration=f.get('seconds') or 0) for f in tracks],playable=len(tracks)<=500)
    if action=='albumCover':
        item=tv._file(tracks[0]['id'])
        if not item:
            abort(404)
        try:
            image,_=catalog.cached_thumbnail(item[0])
        except (ValueError,OSError):
            abort(404)
        if not _grant(g.ha_uid,grant,True):
            abort(403)
        return current_app.response_class(image,mimetype='image/jpeg')
    if len(tracks)>500:
        abort(409)
    return [f['id'] for f in tracks]


def handle(uid,grant,body):
    account(uid)
    action=body.get('action')
    if action=='playlistTracks':
        value=body.get('value')
        if not isinstance(value,str) or len(value)>128:
            abort(400)
        selected=_playlists(uid,value)
        if not selected or len(selected)>500:
            abort(409)
        rows=[]
        for fid in selected:
            row=library_ui.data['files'].get(fid,{})
            track=tv._track(row)
            rows.append(dict(title=track['title'],artist=track['artist'],duration=row.get('seconds') or 0))
        return dict(tracks=rows)
    if action=='playlistCover':
        return _playlist_cover(uid,grant,body.get('value'))
    if action in ('browse','albumCover'):
        return _albums(grant,action,body.get('value'))
    player=current_app.extensions['dlna_queue']
    with dlna.lock:
        q=player.current
        if q and q['owner']!=uid:
            q=None
        if q:
            q=dict(q)
    room=None if q else _room(uid)
    if room and not room.get('outputId') and room.get('web_id'):
        # Sharing a browser makes it selectable, never the default player.
        with _guard:
            if _selected.get(grant)!=room['web_id']:
                room=None
    choices=_outputs(uid)
    target=_target(uid,grant,choices,q,room)
    key,dev=choices.get(target,(None,None))
    active=q or room
    revision=q['revision'] if q else 0
    ref=(q['id'] if q else room['revision'] if room else 'idle')
    ref=hashlib.sha256((grant+'|'+ref+'|'+str(key)).encode()).hexdigest()
    result=dict(bridge=identity(uid),online=True,active=bool(active),id=ref,revision=revision,
                sources=list(choices),source=target)
    files=list(q['keys'] if q else room['files'] if room else ())
    index=active['index'] if active else 0
    hdmi=bool(dev and dev.get('receiver')=='0'*32 and (q or room and room.get('outputId')==key))
    if action=='status':
        result['playlists']=_playlists(uid)
        result['albums']=g.ha_albums
        result.update(g.ha_palette)
        if active:
            if hdmi:
                live=tv._hdmi(uid)
                if not live:
                    return dict(result,active=False,state='starting' if q and q['state']=='starting' else 'idle')
                (_,_,_,ids),ms,stamp,playing=live
                if files[index]!=ids[0]:
                    matches=[i for i,fid in enumerate(files) if fid==ids[0]]
                    if len(matches)!=1:
                        return dict(result,active=False,state='starting')
                    index=matches[0]
            result.update(_describe(files,index,uid),artId=_art_id(grant,files[index]))
            if hdmi:
                elapsed=max(0,time.monotonic()-stamp) if playing else 0
                result.update(state='playing' if playing else 'paused',time=ms/1000+elapsed)
            elif q:
                result.update(state=q['state'],time=q['position'],duration=q['duration'])
            else:
                elapsed=max(0,time.monotonic()-room['stamp']) if room['playing'] else 0
                result.update(state='playing' if room['playing'] else 'paused',time=room['position']/1000+elapsed)
            if dev and dev.get('batchVolume') and (q or room.get('outputId')==key):
                result.update(dlna.observed_sound(dev))
        return result
    if body.get('id')!=ref or type(body.get('revision'))!=int or body['revision']!=revision:
        abort(409)
    value=body.get('value')
    if action=='play' and room and dev and not room.get('outputId') and not room['playing']:
        # A local, paused browser is not the selected remote destination.
        action,value='source',target
    if action=='source':
        if not isinstance(value,str) or value not in choices:
            abort(409)
        dest,device=choices[value]
        if q and dest!=q['device']:
            permitted=frozenset(files)
            def allow_transfer(device_id,fid):
                return device_id==dest and fid in permitted and _grant(uid,grant) and bool(account(uid))
            if device:
                player.transfer(uid,q,dest,allow_transfer)
            else:
                player.dispatch(uid,dict(action='stop',id=q['id'],revision=revision),
                                allowed=lambda d,f:d==q['device'] and _grant(uid,grant))
                _web_command(uid,dest,files,index,int(q['position']*1000))
        if room and dest!=room.get('outputId'):
            if device:
                _room_command(uid,room,'destination',dict(id=dest,name=device['name'],
                    airplay=bool(device.get('airplay')),hdmi=device.get('receiver')=='0'*32,
                    batchVolume=bool(device.get('batchVolume'))))
            else:
                _web_command(uid,dest,files,index,room['position'])
        with _guard:
            _selected[grant]=dest
        return dict(ok=True)
    if action in ('playlist','album','playlistAt','albumAt'):
        start=0
        if action in ('playlistAt','albumAt'):
            action=action[:-2]
            if not isinstance(value,dict) or set(value)!={action,'index'}:
                abort(400)
            start,value=value['index'],value[action]
        if not key or not isinstance(value,str):
            abort(409)
        selected=_albums(grant,action,value) if action=='album' else _playlists(uid,value)
        if not selected or type(start) is not int or not 0<=start<len(selected):
            abort(409)
        if q and files==selected:
            player.dispatch(uid,dict(action='jump',id=q['id'],revision=revision,index=start),
                            allowed=lambda d,f:d==key and f in files and _grant(uid,grant,action=='album'))
        elif not dev:
            _web_command(uid,key,selected,start,0)
        elif room and room.get('outputId')==key:
            _room_command(uid,room,'playlistAt' if start else 'playlist',dict(files=selected,index=start) if start else selected)
        elif room and (room['playing'] or room.get('outputId')):
            abort(409)  # Do not silently redirect an active browser to another output.
        else:
            permitted=frozenset(selected)
            def allow(device,fid):
                return device==key and fid in permitted and _grant(uid,grant,action=='album') and bool(account(uid))
            player.dispatch(uid,dict(action='start',device=key,keys=selected),allowed=allow,
                            personal=True,start_index=start,replace=(q['id'],revision) if q else None)
        return dict(ok=True)
    if not active:
        abort(409)
    if action=='jump':
        if type(value) is not int or not 0<=value<len(files) or not key:
            abort(409)
        if q:
            player.dispatch(uid,dict(action='jump',id=q['id'],revision=revision,index=value),
                            allowed=lambda d,f:d==key and f in files and _grant(uid,grant))
        elif key==(room.get('outputId') or room.get('web_id')):
            _room_command(uid,room,'jump',value)
        else:
            abort(409)
        return dict(ok=True)
    if action=='cover':
        if hdmi:
            live=tv._hdmi(uid)
            if not live or live[0][3][0] not in files:
                abort(409)
            index=files.index(live[0][3][0])
        if value is not None and value!=_art_id(grant,files[index]):
            abort(409)
        item=tv._file(files[index])
        if not item:
            abort(404)
        image=catalog.thumbnail(item[0])
        if not _grant(uid,grant):
            abort(403)
        return current_app.response_class(image,mimetype='image/jpeg')
    if action in ('mute','unmute','volume_up','volume_down'):
        if not dev or not dev.get('batchVolume') or not (q or room.get('outputId')==key):
            abort(409)
        op,step={'mute':('mute','1'),'unmute':('mute','0'),'volume_up':('volume','1'),
                 'volume_down':('volume','-1')}[action]
        dlna.sound(dev,dict(action=op,value=step))
    elif action in ('play','pause','next','previous','stop'):
        if q:
            player.dispatch(uid,dict(action=action,id=q['id'],revision=revision),
                            allowed=lambda d,f:d==q['device'] and f in files and _grant(uid,grant))
        elif not key or key!=(room.get('outputId') or room.get('web_id')):
            abort(409)
        elif hdmi and action in ('next','previous'):
            _skip_hdmi(uid,key,files[index],action)
        elif action in ('play','pause'):
            if room['playing']!=(action=='play'):
                _room_command(uid,room,'toggle')
        else:
            _room_command(uid,room,action)
    else:
        abort(400)
    return dict(ok=True)
