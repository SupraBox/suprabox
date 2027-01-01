"""Direct or relayed UPnP AV control. Discovery on demand only."""
import http.client
import io
import hashlib
import json
import tempfile
from concurrent.futures import ThreadPoolExecutor
import os
import re
import secrets
import socket
import threading
import time
from xml.etree import ElementTree as ET

from werkzeug.wsgi import ClosingIterator
from flask import abort, jsonify, request, send_file, has_request_context
import module_policy
import catalog
import dlna_audio
from pathlib import Path

import relay_core
import upnp
from upnp import Error, UnsupportedSeek, FormatError, RENDERER, lan, metadata, timestamp

devices = {}
sessions = {}
lock = threading.Lock()
discovery = threading.Lock()
_epoch = 0


def base(value=None):
    value = (os.getenv('DLNA_BASE_URL','') if value is None else value).strip().rstrip('/')
    if not value:
        raise Error('Configure DLNA_BASE_URL avec l’adresse LAN de SupraBox.')
    if re.fullmatch(r'[0-9.]+:[0-9]+',value):
        value = 'http://'+value
    try:
        u = lan(value)
    except Error:
        raise Error('Corrige DLNA_BASE_URL dans la stack. Indique l’adresse de SupraBox avec son port, par exemple http://192.168.1.10:8787.') from None
    if u.path or '?' in value or '#' in value:
        raise Error('DLNA_BASE_URL doit contenir seulement l’origine HTTP.')
    # Browser origins omit the default HTTP port (including Quick Connect).
    return 'http://'+u.hostname if u.port==80 else value


def _enabled():
    if not module_policy.enabled('dlna'):
        raise Error('DLNA désactivé.')


def xml(url, body=None, headers=None):
    _enabled()
    if relay_core.enabled():
        raise Error('Accès direct au réseau désactivé en mode relais.')
    return upnp.xml(url, body, headers)


def describe(url, expected=None):
    result=upnp.describe(url, expected, fetch=xml)
    result['description']=url
    return result


def search():
    if relay_core.enabled():
        raise Error('Recherche directe désactivée en mode relais.')
    return upnp.search(resolve=describe, check=_enabled)


def soap(device, action, **args):
    _enabled()
    if 'relay' in device:
        return relay_core.command(device, action, args)
    return upnp.soap(device, action, fetch=xml, **args)


def check_transport():
    if not relay_core.enabled():
        base()


def seconds(value):
    match = re.fullmatch(r'(\d{1,4}):(\d\d):(\d\d)(?:\.\d+)?',value or '')
    if match:
        h,m,s = map(int,match.groups())
        return h*3600+m*60+s


def module_disabled():
    # No final SOAP call: the network is off limits from this point on.
    global _epoch
    with lock:
        _epoch += 1
        devices.clear()
        for handle in list(sessions):
            revoke(handle)
    dlna_audio.cancel_all()


def revoke(handle):
    session = sessions.pop(handle,None)
    if session:
        session['revoked'] = True
        discard_next(session)
    if session and session.get('segment'):
        session['segment'].cleanup()
    if session and session.get('timer'):
        session['timer'].cancel()
    if session and session.get('temp'):
        session['temp'].cleanup()


def revoke_account(owner):
    """Call after session revocation, disablement or loss of admin rights."""
    with lock:
        for handle, session in list(sessions.items()):
            if session['device']['owner']==owner:
                revoke(handle)
        for key, device in list(devices.items()):
            if device['owner']==owner:
                del devices[key]


def expire(handle):
    with lock:
        revoke(handle)


def purge():
    now = time.monotonic()
    for cache in (devices,sessions):
        for key in list(cache):
            if cache[key]['until']<=now:
                if cache is sessions:
                    revoke(key)
                else:
                    del cache[key]


commands = threading.Lock()


def sink_types(device):
    if not device.get('manager'):
        return set()
    try:
        sink = soap(device['manager'],'GetProtocolInfo').get('Sink','')
    except (Error,OSError,ValueError,ET.ParseError,http.client.HTTPException):
        return set()
    types = set()
    for entry in sink.lower().split(','):
        parts = entry.strip().split(':',3)
        if len(parts)==4 and parts[0] in ('http-get','*'):
            types.add(parts[2].split(';')[0].strip())
    return types


def supports(types,path):
    aliases = {'.opus':{'audio/ogg','audio/opus','application/ogg','audio/x-ogg'},
               '.flac':{'audio/flac','audio/x-flac','application/flac'},
               '.mp3':{'audio/mpeg','audio/mp3'},'.wma':{'audio/x-ms-wma'}}
    return bool(types.intersection(aliases.get(path.suffix.lower(),set()) | {'*','*/*','audio/*','application/*'}))


_TRANSPORT_ERRORS=(Error,OSError,ET.ParseError,http.client.HTTPException)


def _avr_idle(device, previous, *, force=False):
    """Stop only a known SupraBox stream, never another controller's media."""
    if not force and not device.get('relativeHK'):
        return
    deadline=time.monotonic()+3
    sent=False
    while True:
        state=soap(device,'GetTransportInfo').get('CurrentTransportState')
        if state in ('STOPPED','NO_MEDIA_PRESENT'):
            return
        if not sent:
            uri=soap(device,'GetPositionInfo').get('TrackURI')
            if not previous or uri!=previous:
                # A fresh user selection can load a URI, but cannot stop
                # unrelated playback based on a stale session.
                if previous:
                    raise Error('La source du récepteur a changé.')
                return
            sent=True
            try:
                soap(device,'Stop')
            except _TRANSPORT_ERRORS:
                # A lost Stop response is not a reason to send another Stop.
                pass
        if time.monotonic()>=deadline:
            raise Error('Le récepteur ne confirme pas son arrêt.')
        time.sleep(.15)


def _load_transport(session, data, previous=None):
    device=session['device']
    avr=device.get('relativeHK')
    if session.get('revoked'):
        abort(409)
    session['previous_uri']=previous
    try:
        soap(device,'SetAVTransportURI',CurrentURI=session['uri'],CurrentURIMetaData=data)
    except FormatError:
        raise
    except _TRANSPORT_ERRORS:
        if not avr or soap(device,'GetPositionInfo').get('TrackURI')!=session['uri']:
            raise
    if session.get('revoked'):
        abort(409)
    if not avr:
        _play_loaded(session)
        return
    # The URI may already be buffered or playing when Play returns an error.
    # Preserve the ticket while polling instead of rolling back a live slice.
    session.update(confirming=True,can_restart=True)
    try:
        soap(device,'Play',Speed=1)
    except (upnp.PlayRefused, FormatError):
        raise
    except _TRANSPORT_ERRORS:
        pass


def _play_loaded(session):
    """Retry a transient Play refusal only while our own URL is stopped."""
    device=session['device']
    session['can_restart']=True
    resume=session.pop('initial_ms',0)
    def play():
        if not resume:
            return soap(device,'Play',Speed=1)
        result=soap(device,'Play',Speed=1,ResumeMs=resume)
        if result.get('StartedMs')==str(resume):
            session['started_ms']=resume
    try:
        play()
    except (upnp.PlayRefused, FormatError):
        raise
    except Error:
        time.sleep(.35)
        state=soap(device,'GetTransportInfo').get('CurrentTransportState')
        pos=soap(device,'GetPositionInfo')
        if pos.get('TrackURI')!=session['uri']:
            raise
        if state=='PLAYING':
            return
        if state!='STOPPED' or seconds(pos.get('RelTime'))!=0:
            raise
        session['can_restart']=False
        play()


def start(device, key, resolve, mp3, auto=False, wma=False, best=True, allowed=None, offset=0, initial_ms=0, takeover=False):
    _enabled()
    if (mp3 or wma) and best and not offset:
        key = dlna_audio.source(key)
    if mp3:
        mp3 = not dlna_audio.direct_mp3(resolve(key)[0])
    path,mime = resolve(key)
    stamp = catalog.stamp(path)
    handle = secrets.token_urlsafe(24)
    previous=previous_handle=None
    with lock:
        purge()
        for old in list(sessions):
            if sessions[old]['device']['control']==device['control']:
                if sessions[old]['device']['owner']!=device['owner'] and not takeover:
                    abort(409)
                previous=sessions[old]['uri']
                previous_handle=old
        if len(sessions)-int(previous_handle is not None)>=16:
            raise Error('Trop de lectures simultanées.')
        if (mp3 or wma) and sum(bool(s['temp']) for h,s in sessions.items() if h!=previous_handle)>=2:
            raise Error('Deux conversions sont déjà en cours de lecture.')
    temp = dlna_audio.prepare(path,wma=wma) if mp3 or wma else None
    resource = path
    if temp:
        mime = 'audio/x-ms-wma' if wma else 'audio/mpeg'
        resource = Path(temp.name)/('audio.wma' if wma else 'audio.mp3')
    ticket = secrets.token_urlsafe(32)+resource.suffix.lower()
    uri = (device.get('origin') or base())+'/listen/cast/'+ticket
    duration = dlna_audio.duration(resource)
    try:
        segment,part=dlna_audio.segment(resource,offset) if offset else (None,resource)
    except Exception:
        if temp:temp.cleanup()
        raise
    session = dict(device=device,key=key,stamp=stamp,ticket=ticket,temp=temp,resource=resource,allowed=allowed,
                   mime=mime,duration=duration,offset=offset,best=best,mode='segment' if offset else 'REL_TIME',
                   auto=auto,segment=segment,part=part,
                   until=time.monotonic()+7200,uri=uri,
                   retry=auto and path.suffix.lower() in ('.opus','.flac'), fetched=False)
    if has_request_context() and not allowed and device.get('receiver')=='0'*32:
        import accounts
        raw=accounts._raw()
        if raw:
            session['display_sid']=accounts._sid(raw)
    try:
        if allowed and not allowed(device['id'],key):
            abort(403)
        data=metadata(uri,mime,path.stem,duration-offset,part.stat().st_size,bool(temp))
        # Keep the old ticket and backing files live during Stop. The receiver
        # can issue Range requests synchronously, so never hold lock here.
        _avr_idle(device,previous)
        with lock:
            if device['id'] not in devices:
                abort(403)
            if previous_handle is not None:
                if sessions.get(previous_handle,{}).get('uri')!=previous:
                    abort(409)
                revoke(previous_handle)
            sessions[handle] = session
            if temp or resource.suffix.lower() in ('.mp3','.wma','.flac'):
                timer = session['timer'] = threading.Timer(7200,expire,args=(handle,))
                timer.daemon=True
                timer.start()
        if (initial_ms and 'relay' in device and (device.get('receiver')=='0'*32 or device.get('airplay'))
                and duration and 0<initial_ms<duration*1000):
            session['initial_ms']=initial_ms
        _load_transport(session,data,previous)
    except Exception:
        with lock:
            if handle in sessions:
                revoke(handle)
            else:
                if segment:segment.cleanup()
                if temp:temp.cleanup()
        raise
    session['started'] = time.monotonic()
    return dict(session=handle,projectionId=_projection_id(handle) if session.get('display_sid') else None,
                sourceKey=key,source=path.suffix[1:].upper(),duration=round(duration),offset=offset,startedMs=session.get("started_ms",0),starting=session.get('confirming',False),
                output='AirPlay ALAC 16 bits · 44,1 kHz' if device.get('airplay') else 'WMA 192 kb/s' if wma else 'MP3 320 kb/s CBR' if temp else path.suffix[1:].upper()+' direct')


def _receiver_key(device):
    identity=device.get('udn') or (device['control']+'|'+device['name'])
    return hashlib.sha256(identity.encode()).hexdigest()


# Per account and renderer. Keep the existing filename to migrate pause lists
# atomically, without resurrecting an old pause preference after a reset.
_cap_lock=threading.Lock()
_capabilities={'pause','mute','volume','next','seek.flac','seek.mp3','seek.wma'}


def _profiles(device):
    path=_receiver_path(device['owner']).with_suffix('.pause.json')
    try:
        rows=json.loads(path.read_text())
    except FileNotFoundError:
        rows={}
    except ValueError as exc:
        raise OSError('Invalid receiver profiles') from exc
    if isinstance(rows,list):
        rows={k:['pause'] for k in rows if isinstance(k,str)}
    if not isinstance(rows,dict):
        raise OSError('Invalid receiver profiles')
    return path,{k:[v for v in values if isinstance(v,str) and v in _capabilities]
                 for k,values in rows.items() if isinstance(values,list)}


def _fallbacks(device):
    with _cap_lock:
        try:
            return _profiles(device)[1].get(_receiver_key(device),[])
        except OSError:
            return []


def _remember(device,feature):
    # None means an explicit reset. A failed disk write must not cause a
    # successful transport or volume command to be repeated.
    with _cap_lock:
        try:
            path,rows=_profiles(device)
            key=_receiver_key(device)
            values=rows.pop(key,[])
            if feature is not None:
                if feature in values or feature not in _capabilities:
                    return
                rows[key]=values+[feature]
            tmp=None
            try:
                with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as f:
                    tmp=Path(f.name)
                    json.dump(dict(list(rows.items())[-32:]),f)
                os.replace(tmp,path)
            finally:
                if tmp:tmp.unlink(missing_ok=True)
        except OSError:
            if feature is None:
                raise Error('Réinitialisation impossible.')


def _paused(t):
    return dict(state='PAUSED_PLAYBACK',time=t,software=True)


def _pause(session):
    device=session['device']
    can_slice=session['resource'].suffix.lower() in ('.flac','.mp3','.wma')
    learned=can_slice and 'pause' in _fallbacks(device)
    if not learned:
        try:
            current=soap(device,'GetPositionInfo')
        except Error:
            current={}
        if current.get('TrackURI') not in (None,'','NOT_IMPLEMENTED',session['uri']):
            raise Error('La source du récepteur a changé.')
        try:
            soap(device,'Pause')
        except Error:
            # A rejected action may still have been applied. Check the transport.
            pass
        for delay in (0,.25,.5):
            if delay:
                time.sleep(delay)
            state=soap(device,'GetTransportInfo').get('CurrentTransportState')
            if state=='PAUSED_PLAYBACK':
                return {}
            if state not in ('PLAYING','TRANSITIONING'):
                break
        if state!='PLAYING' or not can_slice:
            raise Error('Pause non confirmée par le récepteur.')
    pos=soap(device,'GetPositionInfo')
    if pos.get('TrackURI')!=session['uri']:
        raise Error('La source du récepteur a changé.')
    elapsed=seconds(pos.get('RelTime'))
    if elapsed is None:
        elapsed=seconds(pos.get('AbsTime'))
    if elapsed is None or elapsed+session['offset']>=session['duration']:
        raise Error('Position de reprise indisponible.')
    t=elapsed+session['offset']
    _avr_idle(device,session['uri'],force=True)
    with lock:
        if session.get('revoked'):
            abort(409)
        session.update(soft_pause=t,ticket=None)
        discard_next(session)
        session.pop('attempted',None)
    if not learned:
        _remember(device,'pause')
    return _paused(t)


def seek(session,t,resolve, *, resume=False):
    device=session['device']
    if type(t)!=int or not 0<=t<360000:
        abort(400)
    if t>=session['duration']:
        raise Error('Position en dehors de la piste.')
    if resume:
        if session['allowed'] and not session['allowed'](device['id'],session['key']):
            abort(403)
    elif 'soft_pause' in session:
        session['soft_pause']=t
        return _paused(t)
    try:
        current=soap(device,'GetPositionInfo')
    except Error:
        current={}
    if current.get('TrackURI') not in (None,'','NOT_IMPLEMENTED',session['uri']):
        raise Error('La source du récepteur a changé.')
    feature='seek'+session['resource'].suffix.lower()
    trying=not resume and session['mode']!='segment' and feature not in _fallbacks(device)
    if trying:
        for unit in dict.fromkeys((session['mode'],'REL_TIME','ABS_TIME')):
            try:
                soap(device,'Seek',Unit=unit,Target=timestamp(t))
                # A SOAP acknowledgement can precede playback or be ignored.
                # Only replace an unchanged, still-playing resource.
                previous=seconds(current.get('RelTime'))
                if previous is not None and abs(previous-t)>2 and previous<=session['duration']:
                    for delay in (.3,.7):
                        time.sleep(delay)
                        try:
                            pos=soap(device,'GetPositionInfo')
                        except Error:
                            break
                        if pos.get('TrackURI') not in (None,'','NOT_IMPLEMENTED',session['uri']):
                            raise Error('La source du récepteur a changé.')
                        actual=seconds(pos.get('RelTime'))
                        if actual is None or abs(actual-t)<=2 or abs(actual-previous)>2:
                            break
                    else:
                        break
                session.pop('last_progress',None)
                session.pop('zero_since',None)
                session['mode']=unit
                return dict(time=t,mode=unit)
            except UnsupportedSeek:
                continue
    resource=session['resource']
    if resource.suffix.lower() not in ('.mp3','.wma','.flac'):
        raise Error('Déplacement refusé par la sortie. Essaie le mode MP3.')
    state=soap(device,'GetTransportInfo').get('CurrentTransportState')
    if resume:
        if state not in ('STOPPED','NO_MEDIA_PRESENT'):
            raise Error('La sortie est occupée.')
    elif state!='PLAYING':
        raise Error('Relance la lecture pour te déplacer sur cette sortie.')
    src=resolve(session['key'])[0]
    if catalog.stamp(src)!=session['stamp']:
        abort(409)
    # Rotate the per-receiver URL before SetAVTransportURI, as some renderers
    # read it synchronously. Always cut from the full resource, never the last slice.
    segment,part=dlna_audio.segment(resource,t) if t else (None,resource)
    ticket=secrets.token_urlsafe(32)+resource.suffix.lower()
    uri=(device.get('origin') or base())+'/listen/cast/'+ticket
    old=None
    try:
        data=metadata(uri,session['mime'],src.stem,session['duration']-t,part.stat().st_size,bool(session['temp']))
        if resume:
            if soap(device,'GetTransportInfo').get('CurrentTransportState') not in ('STOPPED','NO_MEDIA_PRESENT'):
                raise Error('La sortie est occupée.')
        else:
            _avr_idle(device,session['uri'])
        with lock:
            if not any(s is session for s in sessions.values()):
                raise Error('Session expirée.')
            old=session.copy()
            session.pop("soft_pause",None)
            session.pop('last_progress',None)
            session.pop('zero_since',None)
            session.update(segment=segment,part=part,offset=t,uri=uri,ticket=ticket,mode='segment',
                           fetched=False,retry=session.get('auto',False) and resource.suffix.lower()=='.flac')
        _load_transport(session,data,old['uri'])
    except Exception:
        with lock:
            if old and not session.get('revoked'):
                session.clear()
                session.update(old)
        if segment:segment.cleanup()
        raise
    with lock:
        discard_next(session)
        session.pop('attempted',None)
    if trying:
        _remember(device,feature)
    if old.get('segment'):old['segment'].cleanup()
    session['started']=time.monotonic()
    return dict(time=t,mode='segment',**({'starting':True} if session.get('confirming') else {}))


def _relative_step(device,value):
    _enabled()
    if 'relay' in device:
        relay_core.command(device,'HKStep',dict(step=value))
    elif not relay_core.enabled():
        upnp.hk_step(device,value)
    else:
        abort(409)


_sound_reader = threading.BoundedSemaphore(1)


def observed_sound(device):
    """Neither HA status reader should occupy an HTTP worker waiting for the Pi."""
    now=time.monotonic()
    stamp,values=device.get('_observed_sound',(-1000,{}))
    if now-stamp>2 and _sound_reader.acquire(False):
        def read():
            try:
                if not commands.locked():
                    data=sound(device,dict(action='sound'))
                    device['_observed_sound']=(time.monotonic(),data)
            except (Error,OSError,ValueError):
                pass
            finally:
                _sound_reader.release()
        threading.Thread(target=read,daemon=True,name='ha-sound').start()
    return values if now-stamp<15 else {}


def sound(device,body):
    service=device.get('rendering')
    steps=device.get('relativeHK',False)
    action=body['action']
    value=body.get('value')
    if device.get('batchVolume') and action in ('sound','volume'):
        if action=='volume' and value not in ('1','-1','2','-2','3','-3'):
            abort(400)
        reply=soap(device,'BridgeVolume',steps=int(value) if action=='volume' else 0)
        if not re.fullmatch('100|[1-9]?[0-9]',reply.get('level','')) or reply.get('via') not in (('AirPlay','mpv') if device.get('airplay') else ('CEC','mpv')):
            raise Error('Volume indisponible.')
        if reply.get('idle')=='1':
            return {}
        result=dict(volume=int(reply['level']),volumeVia=reply['via'])
        if action=='sound':
            muted = reply.get('CurrentMute')
            if muted not in ('0','1'):
                muted = soap(service,'GetMute',Channel='Master').get('CurrentMute')
            result['mute'] = muted=='1'
        return result
    if ((action=='volume' and value not in ('1','-1')) or
            (action=='mute' and value not in ('0','1'))):
        abort(400)
    memory=device.setdefault('sound_memory',{})
    learned=_fallbacks(device)
    result={}

    def read(kind):
        raw=soap(service,'Get'+kind,Channel='Master').get('Current'+kind,'').lower()
        if kind=='Mute' and raw in ('0','1','true','false'):
            return raw in ('1','true')
        if kind=='Volume' and re.fullmatch('100|[1-9]?[0-9]',raw):
            return int(raw)
        raise Error('Commande DLNA indisponible.')

    if action in ('volume','sound'):
        level=None
        if service and not (steps and 'volume' in learned):
            try:
                level=read('Volume')
            except _TRANSPORT_ERRORS:
                if action=='volume' and not steps:
                    raise
        # An adapter with an independent step command can safely handle a
        # missing or ambiguous zero. Never synthesize a starting volume.
        if steps and not level:
            result['relative']=True
            if action=='volume':
                _relative_step(device,value)
                if level==0:
                    _remember(device,'volume')
        elif level is not None:
            if action=='volume':
                step=5 if device.get('receiver')=='0'*32 and device.get('volumeStep')==5 else 1
                desired=max(0,min(100,level+step*int(value)))
                if desired!=level:
                    soap(service,'SetVolume',Channel='Master',DesiredVolume=str(desired))
                    level=read('Volume')
                    if steps and level!=desired:
                        time.sleep(.25)
                        level=read('Volume')
                        if level!=desired:
                            _remember(device,'volume')
                            return dict(relative=True)
            result['volume']=level
    if not service or action=='volume':
        return result

    if action=='mute':
        # Always send the explicit state. A stale GetMute must never block unmute.
        soap(service,'SetMute',Channel='Master',DesiredMute=value)
        desired=value=='1'
        memory['mute']=desired
        if 'mute' not in learned:
            try:
                if read('Mute')!=desired:
                    time.sleep(.25)
                    if read('Mute')!=desired:
                        _remember(device,'mute')
            except _TRANSPORT_ERRORS:
                pass
        result['mute']=desired
    elif 'mute' in learned and 'mute' in memory:
        result['mute']=memory['mute']
    else:
        try:
            result['mute']=read('Mute')
        except _TRANSPORT_ERRORS:
            pass
    return result


def discard_next(session):
    session.pop('ignore_next_learning',None)
    pending=session.pop('upcoming',None)
    if pending:
        pending['revoked']=True


def prepare_next(session,key,resolve):
    # A speculative command must never interrupt the current track.
    if not session.get('cancel_pending') and session.get('attempted')==key:
        return
    device=session['device']
    hdmi='relay' in device and (device.get('receiver')=='0'*32 or device.get('airplay'))
    with lock:
        cancel=hdmi and bool(session.get('upcoming') or session.get('cancel_pending'))
        discard_next(session)
        session['attempted']=key
    if cancel:
        try:
            soap(device,'SetNextAVTransportURI',NextURI='',NextURIMetaData='',Preload='1')
        except _TRANSPORT_ERRORS:
            # Retry a lost cancellation on the next status, never cache a failure.
            session.pop('attempted',None)
            session['cancel_pending']=True
            return
        session.pop('cancel_pending',None)
    if not key or session.get('temp') or session.get('revoked'):
        return
    if not hdmi and 'next' in _fallbacks(device):
        return
    allowed=session.get('allowed')
    try:
        if allowed and not allowed(device['id'],key):
            return
        path,mime=resolve(key)
        if not hdmi and (mime!=session['mime'] or path.suffix.lower()!=session['resource'].suffix.lower()):
            return
        ticket=secrets.token_urlsafe(32)+path.suffix.lower()
        uri=(device.get('origin') or base())+'/listen/cast/'+ticket
        duration=dlna_audio.duration(path)
        data=metadata(uri,mime,path.stem,duration,path.stat().st_size,False)
        pending=dict(device=device,key=key,stamp=catalog.stamp(path),ticket=ticket,temp=None,
                     resource=path,allowed=allowed,mime=mime,duration=duration,offset=0,
                     best=session['best'],mode='REL_TIME',until=session['until'],uri=uri,
                     auto=session.get('auto',False),retry=False,fetched=False,autonomous=session.get('autonomous',False))
        with lock:
            if session.get('revoked'):
                return
            pending['display_sid']=session.get('display_sid')
            session['upcoming']=pending
        soap(device,'SetNextAVTransportURI',NextURI=uri,NextURIMetaData=data,
             **({'Preload':'1'} if hdmi else {}))
    except Exception as exc:
        if isinstance(exc,upnp.UnsupportedNext) and not session.get('revoked'):
            _remember(device,'next')
        with lock:
            discard_next(session)
            if hdmi and not session.get('revoked') and session.get('preload_retries',0)<2:
                session['preload_retries']=session.get('preload_retries',0)+1
                session.pop('attempted',None)


def _projection(session,state,position):
    # Reuse confirmed player telemetry. Display polling never operates the renderer.
    if session['device'].get('receiver')!='0'*32:
        return
    with lock:
        if state in ('PLAYING','PAUSED_PLAYBACK') and position is not None:
            session['projection']=(time.monotonic(),round(1000*position),state=='PLAYING')
        else:
            session.pop('projection',None)


def _projection_id(handle):
    return hashlib.sha256(handle.encode()).hexdigest()


def _recover_hdmi(body, owner, shared):
    """Match this tab to a live, authenticated HDMI projection without sending transport commands."""
    import accounts
    raw = accounts._raw()
    if not raw:
        abort(403)
    sid = accounts._sid(raw)
    with lock:
        now = time.monotonic()
        for handle, item in sessions.items():
            dev = item['device']
            if (dev['owner'] != owner or not dev.get('relay') or dev.get('receiver') != '0'*32
                    or item.get('display_sid') != sid or item.get('autonomous') or item.get('allowed')
                    or item.get('revoked') or item['until'] <= now or item['key'] != body.get('key')
                    or _projection_id(handle) != body.get('projectionId')):
                continue
            current = devices.get(dev['id'])
            if not current or current['until'] <= now or current.get('relay') != dev['relay'] or current.get('receiver') != dev['receiver'] or current['owner'] != owner:
                break
            # Keep the parent handle. The first regular poll acknowledges any track transition.
            frame = item.get('projection')
            upcoming = (item.get('upcoming') or {}).get('projection')
            if upcoming and 0 <= now-upcoming[0] < 12:
                frame = (now, round(item['duration']*1000), upcoming[2])
            if not frame or not 0 <= now-frame[0] < 12:
                return dict(waiting=True)
            stamp, ms, playing = frame
            position = min(item['duration'], ms/1000 + (now-stamp if playing else 0))
            codec = item['resource'].suffix[1:].upper()
            receiver = dict(id=dev['id'], name=dev['name'], hdmi=True,
                            ip='' if shared else dev['ip'], batchVolume=bool(dev.get('batchVolume')))
            return dict(session=handle, projectionId=body['projectionId'], receiver=receiver,
                        sourceKey=item['key'], source=codec, output=codec+' direct' if not item.get('temp') else codec,
                        duration=round(item['duration']), time=position, state='PLAYING' if playing else 'PAUSED_PLAYBACK')
    return dict(ended=True)


def control(body, resolve, owner, *, allowed=None, takeover=False):
    _enabled()
    action = body.get('action')
    handle = body.get('session')
    with lock:
        purge()
        session = sessions.get(handle)
        device = devices.get(body.get('device'))
        if session and session['device']['owner']!=owner:
            abort(404)
        if device and device['owner']!=owner:
            abort(404)
    if action in ('sound','volume','mute'):
        if not device:
            abort(404)
        return sound(device,body)
    if action in ('compatibility','resetCompatibility'):
        if not device:
            abort(404)
        if action=='resetCompatibility':
            _remember(device,None)
            device.setdefault('sound_memory',{}).clear()
            with lock:
                for active in sessions.values():
                    if active['device']['owner']==owner and _receiver_key(active['device'])==_receiver_key(device):
                        if not active.get('upcoming'):
                            active.pop('attempted',None)
                        active['ignore_next_learning']=bool(active.get('upcoming'))
        return dict(fallbacks=_fallbacks(device))
    if action=='formats':
        if not device:
            raise Error('Relance la recherche du récepteur.')
        return dict(wma='audio/x-ms-wma' in sink_types(device))
    if action=='load':
        if not device:
            raise Error('Relance la recherche du récepteur.')
        key = body.get('key','')
        profile = body.get('profile','auto')
        if profile not in ('auto','mp3','native','wma'):
            abort(400)
        initial_ms=body.get('resumeMs',0)
        if type(initial_ms) is not int or not 0<=initial_ms<86400000:
            abort(400)
        best = body.get('selection')!='manual'
        path,mime = resolve(key)
        if device.get('prepareHDMI') and not handle and has_request_context():
            with lock:
                active = any(s['device']['control']==device['control'] for s in sessions.values())
            if not active and (not allowed or allowed(device['id'],key)):
                relay_core.prepare_hdmi(device)
        types = sink_types(device) if profile in ('auto','wma') else set()
        wma_ok = 'audio/x-ms-wma' in types
        if profile=='wma':
            if not wma_ok:
                raise Error('Cette sortie ne déclare pas le WMA. Choisis Automatique ou MP3.')
            return start(device,key,resolve,False,wma=True,best=best,allowed=allowed,initial_ms=initial_ms,takeover=takeover)
        # AVR receivers can omit FLAC from GetProtocolInfo even when playable.
        if profile=='auto' and path.suffix.lower()!='.flac' and not supports(types,path) and types:
            if best:
                for field in ('opusKey','mp3Key'):
                    other=body.get(field)
                    if other and other!=key and supports(types,resolve(other)[0]):
                        key=other
                        path,mime=resolve(key)
                        break
            if not supports(types,path):
                if 'audio/mpeg' in types:
                    return dict(start(device,key,resolve,True,best=best,allowed=allowed,initial_ms=initial_ms,takeover=takeover),reason='Format original non annoncé par la sortie.')
                if wma_ok:
                    return dict(start(device,key,resolve,False,wma=True,best=best,allowed=allowed,initial_ms=initial_ms,takeover=takeover),reason='WMA annoncé par la sortie.')
        try:
            return start(device,key,resolve,profile=='mp3',auto=profile=='auto',best=best,allowed=allowed,initial_ms=initial_ms,takeover=takeover)
        except FormatError:
            if profile!='auto' or (mime=='audio/mpeg' and dlna_audio.direct_mp3(path)):
                raise
            return dict(start(device,key,resolve,True,best=best,allowed=allowed,initial_ms=initial_ms,takeover=takeover),reason='Format original refusé.')
    if not session:
        raise Error('Session expirée. Sélectionne à nouveau la sortie.')
    device = session['device']
    if action in ('play','pause','seek'):
        session['retry'] = session['can_restart'] = False
    if action in ('pause','play'):
        session['confirming']=False
    if 'soft_pause' in session:
        if action in ('status','fallback','pause'):
            return dict(_paused(session['soft_pause']),duration=round(session['duration']))
        if action=='stop':
            with lock:
                revoke(handle)
            return {}
    if action=='stop':
        if device.get('relativeHK'):
            _avr_idle(device,session['uri'])
        else:
            soap(device,'Stop')
        with lock:
            revoke(handle)
    elif action=='play' and 'soft_pause' not in session:
        if has_request_context():
            relay_core.prepare_hdmi(device)
        soap(device,'Play',Speed=1)
    elif action=='pause':
        return _pause(session)
    elif action in ('play','seek'):
        try:
            if action=='play':
                return seek(session,session['soft_pause'],resolve,resume=True)
            return seek(session,body.get('time'),resolve)
        except upnp.PlayRefused:
            # The old URI has been stopped and the new one explicitly refused.
            with lock:
                revoke(handle)
            raise
    elif action in ('status','fallback'):
        try:
            info = soap(device,'GetTransportInfo')
        except _TRANSPORT_ERRORS:
            if session.get('confirming') and time.monotonic()-session['started']<8:
                return dict(starting=True)
            raise
        state = info.get('CurrentTransportState')
        failed = info.get('CurrentTransportStatus')=='ERROR_OCCURRED'
        try:
            # Bridge reads mpv once so state and URI cannot straddle a track boundary.
            pos = info if 'relay' in device and 'TrackURI' in info else soap(device,'GetPositionInfo')
        except _TRANSPORT_ERRORS:
            pos = {}
        pending=session.get('upcoming')
        if pending and pos.get('TrackURI')==pending['uri'] and state=='TRANSITIONING':
            return dict(starting=True)
        if pending and pos.get('TrackURI')==pending['uri'] and state in ('PLAYING','PAUSED_PLAYBACK'):
            key=pending['key']
            if body.get('nextKey')!=key or (pending['allowed'] and not pending['allowed'](device['id'],key)):
                expire(handle)
                abort(409)
            with lock:
                if sessions.get(handle) is not session:
                    abort(409)
                session.pop('upcoming')
                revoke(handle)
                pending['started']=time.monotonic()
                sessions[handle]=pending
            _projection(pending,state,seconds(pos.get('RelTime')))
            codec=pending['resource'].suffix[1:].upper()
            return dict(advanced=True,session=handle,sourceKey=key,source=codec,output='AirPlay ALAC 16 bits · 44,1 kHz' if device.get('airplay') else codec+' direct',
                        duration=round(pending['duration']),state=state,time=seconds(pos.get('RelTime')) or 0)
        elapsed=time.monotonic()-session['started']
        if (session.get('confirming') and elapsed<3 and session.get('previous_uri')
                and pos.get('TrackURI')==session['previous_uri']):
            return dict(starting=True)
        if pos.get('TrackURI') not in (None,'','NOT_IMPLEMENTED',session['uri']):
            with lock:
                revoke(handle)
            raise Error('La source du récepteur a changé.')
        position=seconds(pos.get('RelTime'))
        if position is None:
            position=seconds(pos.get('AbsTime'))
        stalled=False
        if session.get('confirming'):
            ours=pos.get('TrackURI')==session['uri']
            if state in ('PAUSED_PLAYBACK','PAUSED_RECORDING'):
                session['confirming']=False
            elif state=='PLAYING' and not failed and session['fetched'] and position and position<=session['duration']-session['offset']+1:
                session['confirming']=False
                session.pop('previous_uri',None)
            elif not failed and elapsed<8:
                if ours and state=='STOPPED' and session['can_restart'] and elapsed>=1:
                    session['can_restart']=False
                    try:
                        soap(device,'Play',Speed=1)
                    except upnp.PlayRefused:
                        session['retry']=session['confirming']=False
                        raise
                    except _TRANSPORT_ERRORS:
                        pass
                return dict(state=state,starting=True)
            elif elapsed<3 and not session['fetched']:
                return dict(state=state,starting=True)
            else:
                stalled=ours and session['retry'] and elapsed<=20
                if not stalled:
                    raise Error('Lecture impossible. Vérifie le format et l’accès LAN du récepteur.')
        if action=='status' and state=='PLAYING' and not failed and not stalled:
            prepare_next(session,body.get('nextKey'),resolve)
        if (position and not stalled) or state in ('PAUSED_PLAYBACK','PAUSED_RECORDING') or elapsed>20:
            session['retry'] = session['can_restart'] = False
        # A Play acknowledgement is not proof of playback. Never restart a
        # paused, changed or previously progressing resource.
        if (action=='status' and session.get('can_restart') and not failed
                and state=='STOPPED' and position==0 and 1 <= elapsed < 6
                and pos.get('TrackURI')==session['uri']):
            session['can_restart']=False
            try:
                soap(device,'Play',Speed=1)
            except upnp.PlayRefused:
                session['retry']=False
                raise
            except Error:
                if not session['retry']:
                    raise
            return dict(state=state,starting=True)
        stopped = state in ('STOPPED','NO_MEDIA_PRESENT')
        # Some receivers flag ERROR_OCCURRED at the exact end of a valid stream.
        # Require a downloaded, progressing URI and agreement with our own clock.
        if state!='PLAYING' or failed or position!=0 or pos.get('TrackURI')!=session['uri']:
            session.pop('zero_since',None)
        if session['fetched'] and pos.get('TrackURI')==session['uri']:
            if ((state=='PLAYING' or stopped) and position==0 and session.get('last_progress')
                    and session['resource'].suffix.lower()=='.flac'):
                # Some receivers reset the relative clock at EOF, even on a slice.
                # Never advance on a zero at startup, after a seek or in mid-track.
                remaining=session['duration']-session['offset']
                reported=seconds(pos.get('TrackDuration'))
                if (reported and abs(reported-remaining)<=1 and
                        0<=remaining-session['last_progress']<=3 and not session.get('confirming')):
                    if not stopped and not failed:
                        since=session.setdefault('zero_since',time.monotonic())
                        if time.monotonic()-since>=3 and elapsed>=remaining:
                            state='STOPPED'
                            stopped=True
                    if stopped and elapsed>=remaining:
                        failed=False
                        position=round(session['duration'])-session['offset']
            if state=='PLAYING' and not failed and position:
                session['last_progress']=position
            elif failed and state=='NO_MEDIA_PRESENT' and position and session.get('last_progress'):
                if (position==seconds(pos.get('TrackDuration')) and position>=session['last_progress']
                        and abs(position+session['offset']-session['duration'])<=1):
                    failed=False
        if (stopped and not failed and pending and session.get('upcoming') is pending
                and body.get('nextKey')==pending['key']
                and not session.get('ignore_next_learning') and session.get('last_progress')
                and pos.get('TrackURI')==session['uri'] and position
                and abs(position+session['offset']-session['duration'])<=1):
            _remember(device,'next')
        if failed and session['retry'] and not session['fetched'] and elapsed<3:
            return dict(state=state,starting=True)
        # The AVR may reject the announced slice before issuing its first GET.
        refused_slice=(failed and stopped and session['mode']=='segment'
                       and pos.get('TrackURI')==session['uri'] and device.get('relativeHK'))
        retry = stalled or (session['retry'] and (session['fetched'] or refused_slice) and (
            failed or (stopped and elapsed>=6)))
        if retry:
            if action=='status':
                return dict(state=state,fallback=True)
            session['retry'] = False
            if catalog.stamp(resolve(session['key'])[0])!=session['stamp']:
                abort(409)
            return dict(start(device,session['key'],resolve,True,best=session['best'],allowed=allowed,offset=session['offset']),reason='Original reçu sans démarrage.')
        if failed:
            raise Error('Lecture impossible. Vérifie le format et l’accès LAN du récepteur.')
        offset = session['offset']
        duration = round(session['duration']) if offset else seconds(pos.get('TrackDuration')) or round(session['duration'])
        result = dict(state=state,time=position+offset if position is not None else None,duration=duration)
        if device.get('airplay') and pos.get('TrackURI')==session['uri']:
            for field in ('PositionMs','DurationMs'):
                value=pos.get(field)
                if isinstance(value,str) and re.fullmatch('[0-9]{1,8}',value) and int(value)<=86400000:
                    if field=='PositionMs':
                        result['time']=offset+int(value)/1000
                    elif int(value)>0 and not offset:
                        result['duration']=int(value)/1000
        if session['mode']=='segment' and stopped and elapsed<3 and not position:
            result['starting']=True
        if stopped and session['retry'] and elapsed<6:
            result['starting'] = True
        _projection(session,state,result['time'])
        if action=='status' and not session.get('autonomous') and device.get('receiver')=='0'*32:
            session['ha_next']=bool(body.get('nextKey'))
            session['ha_previous']=body.get('hasPrevious')=='1'
            skip=session.pop('ha_skip',None)
            if (skip and time.monotonic()-skip[1]<5 and skip[2]==session['key']
                    and state in ('PLAYING','PAUSED_PLAYBACK') and session.get('ha_'+skip[0])):
                result['skip']=skip[0]
        return result
    else:
        abort(400)
    return {}


def _stream(body, session, ticket):
    for chunk in body:
        if session.get('revoked') or session['ticket']!=ticket or not module_policy.enabled('dlna'):
            break
        yield chunk


def _receiver_path(owner):
    import pipeline
    return pipeline.STATE/('dlna-receivers-'+hashlib.sha256(owner.encode()).hexdigest()+'.json')


def _remembered(owner):
    try:
        rows=json.loads(_receiver_path(owner).read_text())
        if not isinstance(rows,list):
            return []
        return [r for r in rows[:8] if isinstance(r,dict)
                and all(isinstance(r.get(k),str) for k in ('url','ip','name','key'))]
    except (OSError,ValueError):
        return []


def _save_receivers(owner,rows):
    path=_receiver_path(owner)
    with tempfile.NamedTemporaryFile('w',dir=path.parent,delete=False) as f:
        json.dump(rows[:8],f)
    try:
        os.replace(f.name,path)
    finally:
        Path(f.name).unlink(missing_ok=True)


def _probe_saved(row):
    try:
        _enabled()
        dev=describe(row['url'],row['ip'])
        if dev['name']==row['name']:
            return dev
    except (Error,OSError,ValueError,ET.ParseError,http.client.HTTPException):
        pass


def _discover(owner,url):
    # Relays have their own allowlist. Never contact cached LAN URLs in relay mode.
    if relay_core.enabled():
        if url:
            raise Error('En mode relais, configure les récepteurs sur le relais Linux.')
        return relay_core.discover(),[],None
    saved=_remembered(owner)
    diagnostic=None
    offline=[]
    if url:
        found=[describe(url)]
    else:
        try:
            found=search()
        except Error as exc:
            found,diagnostic=[],str(exc)
        except OSError:
            found,diagnostic=[],'Recherche SSDP impossible. Vérifie le réseau du conteneur SupraBox.'
        # SSDP already fetched the description of each responding renderer.
        live={d.get('description') for d in found}
        missing=[r for r in saved if r['url'] not in live]
        with ThreadPoolExecutor(max_workers=4) as pool:
            for row,dev in zip(missing,pool.map(_probe_saved,missing)):
                if dev:
                    found.append(dev)
                else:
                    offline.append({k:row[k] for k in ('key','ip','name')})
    rows=[]
    for dev in found:
        addr=dev.get('description')
        if not addr or '?' in addr or '#' in addr:
            continue
        rows.append(dict(url=addr,ip=dev['ip'],name=dev['name'],
                         key=hashlib.sha256(addr.encode()).hexdigest()))
    fresh={r['url'] for r in rows}
    updated=(rows+[r for r in saved if r['url'] not in fresh])[:8]
    if updated!=saved:
        _enabled()
        _save_receivers(owner,updated)
    # A local HDMI endpoint supplements SSDP. Never query it in direct-only mode.
    if not url and relay_core.with_hdmi() and relay_core.connected():
        try:
            found.extend(d for d in relay_core.discover() if d['receiver']=='0'*32 or d.get('airplay'))
        except Error as exc:
            diagnostic = str(exc)
    return list({d['control']:d for d in found}.values()),offline,diagnostic


def register(app,resolve,require_admin,require_member=None):
    app.add_url_rule("/api/v1/relay/poll", view_func=relay_core.poll, methods=["POST"])

    @app.get('/listen/cast/<ticket>')
    def cast_media(ticket):
        if not module_policy.enabled('dlna'):
            abort(404)
        artwork = ticket.endswith('.jpg')
        if artwork:
            ticket = ticket.removesuffix('.jpg')
        # The renderer may request media while SetAVTransportURI is still pending.
        with lock:
            purge()
            session = next((s for parent in sessions.values() for s in (parent,parent.get('upcoming'))
                            if s and s['ticket']==ticket),None)
        if not session:
            abort(404)
        device = session['device']
        if 'relay' in device:
            if relay_core.identity() != device['relay']:
                abort(404)
        elif request.remote_addr != device['ip']:
            abort(404)
        if session.get('allowed') and not session['allowed'](session['device']['id'],session['key']):
            abort(404)
        path,mime = resolve(session['key'])
        if catalog.stamp(path)!=session['stamp']:
            abort(409)
        if artwork:
            # Always read the authorized original, not a converted or sliced file.
            # Decode outside the session lock, then check for concurrent revocation.
            import library_ui
            record = library_ui.data['files'].get(session['key'])
            if not record or record['stamp'] != session['stamp']:
                abort(404)
            try:
                if catalog.checked(record) != path:
                    abort(404)
                jpeg,_ = catalog.cached_thumbnail(record)
            except Exception:
                abort(404)
            if library_ui.data['files'].get(session['key']) is not record:
                abort(409)
            if session.get('allowed') and not session['allowed'](device['id'],session['key']):
                abort(404)
        with lock:
            purge()
            if session['ticket']!=ticket or not any(s is session or s.get('upcoming') is session for s in sessions.values()):
                abort(404)
            if artwork:
                response = send_file(io.BytesIO(jpeg),mimetype='image/jpeg',conditional=True,
                                     download_name='cover.jpg',etag=False)
                response.headers['Cache-Control']='private, no-store'
            else:
                path,mime = session.get('part',session['resource']),session['mime']
                response = send_file(path,mimetype=mime,conditional=True,download_name=ticket)
            if request.method=='GET' and response.status_code in (200,206):
                if not artwork:
                    session['fetched'] = True
                # A WSGI file wrapper may otherwise send the entire file even
                # after the ticket is revoked. Preserve Range and close hooks.
                body = response.response
                response.response = ClosingIterator(_stream(body, session, ticket), body.close)
        response.headers['transferMode.dlna.org']='Interactive' if artwork else 'Streaming'
        if request.headers.get('getcontentFeatures.dlna.org')=='1':
            response.headers['contentFeatures.dlna.org']='DLNA.ORG_OP=01;DLNA.ORG_CI='+('1' if artwork or session['temp'] else '0')
        return response

    @app.post('/listen/outputs')
    @app.post('/listen/dlna')
    def cast_control():
        shared=request.url_rule.rule=='/listen/outputs'
        if shared and not require_member:
            abort(403)
        owner=require_member() if shared else require_admin()
        epoch = _epoch
        if not module_policy.enabled('dlna'):
            return jsonify(disabled=True,error='DLNA désactivé.'),403
        body = request.get_json(silent=True)
        if not isinstance(body,dict) or any(not isinstance(v,str) for k,v in body.items() if k not in ('time','resumeMs')):
            abort(400)
        action=body.get('action')
        if shared:
            if action not in (
                    'discover','load','play','pause','stop','seek','status','recover','fallback','sound','volume','mute'):
                abort(403)
            if body.get('url') or body.get('profile','auto') not in ('auto','native'):
                abort(403)
            for field in ('key','nextKey','opusKey','mp3Key'):
                if body.get(field) and not re.fullmatch('[a-f0-9]{32}',body[field]):
                    abort(400)
        try:
            check_transport()
            if action=='recover':
                return jsonify(_recover_hdmi(body,owner,shared))
            if action in ('discover','forget'):
                if not discovery.acquire(False):
                    raise Error('Recherche déjà en cours.')
                try:
                    if body['action']=='forget':
                        rows=_remembered(owner)
                        _save_receivers(owner,[r for r in rows if r['key']!=body.get('key')])
                        return jsonify(ok=True)
                    found,offline,diagnostic=_discover(owner,body.get('url'))
                    if shared:
                        offline=[]
                finally:
                    discovery.release()
                choices = []
                _enabled()
                with lock:
                    if epoch != _epoch:
                        abort(403)
                    purge()
                    for dev in found:
                        key = next((k for k,d in devices.items() if d['owner']==owner
                                    and d['control']==dev['control']),None) or secrets.token_urlsafe(24)
                        if key not in devices and len(devices)>=64:
                            raise Error('Limite de récepteurs atteinte.')
                        previous=devices.get(key)
                        devices[key] = dict(dev,owner=owner,id=key,until=time.monotonic()+86400)
                        if previous and _receiver_key(previous)==_receiver_key(dev):
                            devices[key]['sound_memory']=previous.setdefault('sound_memory',{})
                        choices.append(dict(id=key,name=dev['name'],ip='' if shared else dev['ip']))
                        if 'relay' in dev and dev.get('receiver')=='0'*32:
                            choices[-1]['hdmi']=True
                        if dev.get('batchVolume'):
                            choices[-1]['batchVolume']=True
                        if dev.get('airplay'):
                            choices[-1]['airplay']=True
                return jsonify(devices=choices,offline=offline,diagnostic=diagnostic)
            if action in ('volume','sound','mute'):
                with lock:
                    target=devices.get(body.get('device'))
                    if not target or target['owner']!=owner:
                        abort(404)
                    if any(s['device']['control']==target['control'] and s['device']['owner']!=owner
                           for s in sessions.values()):
                        abort(409)
            if action=='volume':
                with lock:
                    target=devices.get(body.get('device'),{})
                if target.get('batchVolume'):
                    return jsonify(control(body,resolve,owner))
            if action in ('formats','sound','compatibility'):
                return jsonify(control(body,resolve,owner))
            if not commands.acquire(False):
                raise Error('Commande DLNA en cours.')
            try:
                with lock:
                    purge()
                    target=devices.get(body.get('device'))
                    takeover=action=='load' and body.get('takeover')=='1'
                    if action=='load' and any(s.get('autonomous') and not (
                            takeover and target and s['device']['control']==target['control'])
                            for s in sessions.values()):
                        abort(409)
                    if action=='status' and body.get('session') not in sessions:
                        return jsonify(code='ended',error='Cette lecture est terminée.'),410
                return jsonify(control(body,resolve,owner,takeover=takeover))
            finally:
                commands.release()
        except upnp.PlayRefused as exc:
            return jsonify(error=str(exc),code='play701'),422
        except (Error,dlna_audio.ConversionError) as exc:
            return jsonify(error=str(exc)),422
        except (OSError,ValueError,ET.ParseError,http.client.HTTPException):
            return jsonify(error='Récepteur inaccessible ou réponse UPnP invalide.'),502
