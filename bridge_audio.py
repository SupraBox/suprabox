"""Authenticated streaming through a bounded, loopback-only gateway for mpv."""
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import secrets
import socket
import tempfile
import threading
import time
import upnp
from relay.audio.engine import Engine, EngineError, Output


def clock(ms):
    s = (ms or 0)//1000
    return f'{s//3600:02}:{s//60%60:02}:{s%60:02}'


def _duration_ms(metadata):
    # Only the duration attribute of the resource, never an embedded URL.
    match = re.search(r'<res\s+[^>]*?\bduration="(\d{1,2}):([0-5]\d):([0-5]\d)(?:\.(\d{1,3}))?"', metadata or '')
    if not match:
        return 0
    return (int(match[1])*3600+int(match[2])*60+int(match[3]))*1000+int((match[4] or '').ljust(3,'0'))


def _span(response, requested):
    """Reject ignored offsets, changed lengths and inconsistent partial responses."""
    size=response.getheader('Content-Length') or ''
    if not re.fullmatch(r'[0-9]{1,20}',size) or not int(size):
        return None
    if response.status==200:
        return (0,int(size)-1,int(size)) if requested in (None,'bytes=0-') else None
    match=re.fullmatch(r'bytes ([0-9]{1,20})-([0-9]{1,20})/([0-9]{1,20})',
                       response.getheader('Content-Range') or '')
    if not requested or not match:
        return None
    start,end,total=map(int,match.groups())
    first,last=requested[6:].split('-')
    expected=int(first) if first else max(0,total-int(last))
    limit=min(total-1,int(last)) if first and last else total-1
    if start==expected and end==limit and end-start+1==int(size):
        return start,end,total
    return None


class _Media(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # The local URL is a short-lived capability.

    def do_GET(self):
        if self.headers.get('Host') != f'127.0.0.1:{self.server.server_port}':
            return self.send_error(403)
        ranges = self.headers.get_all('Range', [])
        if ranges and (len(ranges)!=1 or not re.fullmatch(r'bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})',ranges[0])):
            return self.send_error(416)
        with self.server.lock:
            entry = self.server.routes.get(self.path)
            if not entry:
                return self.send_error(404)
            relay, path = entry
        headers = {'Authorization':relay.auth}
        if ranges:
            headers['Range'] = ranges[0]
        conn = None
        started = False
        try:
            for attempt in range(2):
                with self.server.lock:
                    if self.server.routes.get(self.path) is not entry:
                        return
                conn = relay.connect()
                conn.request(self.command,path,headers=headers)
                with self.server.lock:
                    if self.server.routes.get(self.path) is not entry:
                        return
                    self.server.active[self.request]=(self.path,conn.sock)
                r=conn.getresponse()
                if r.status not in (200,206):
                    if started:
                        return
                    return self.send_error(r.status if r.status in (403,404,416) else 502)
                span = _span(r,headers.get('Range'))
                if started:
                    if span != (offset,end,total):
                        return
                else:
                    if not span:
                        return self.send_error(502)
                    offset,end,total = span
                    started = True
                    self.send_response(r.status)
                    mime={'.flac':'audio/flac','.mp3':'audio/mpeg','.wav':'audio/wav','.opus':'audio/ogg'}
                    self.send_header('Content-Type',mime[Path(path).suffix])
                    self.send_header('Cache-Control','private, no-store')
                    self.send_header('Accept-Ranges','bytes')
                    self.send_header('Content-Length',str(end-offset+1))
                    if r.status==206:
                        self.send_header('Content-Range',f'bytes {offset}-{end}/{total}')
                    self.end_headers()
                if self.command=='HEAD':
                    return
                while offset <= end:
                    try:
                        data=r.read(min(65536,end-offset+1))
                    except (OSError,http.client.HTTPException):
                        break
                    if not data:
                        break
                    with self.server.lock:
                        if self.server.routes.get(self.path) is not entry:
                            return
                    self.wfile.write(data)
                    offset+=len(data)
                if offset>end or attempt:
                    return
                # A single reconnect, at the exact next byte of this same ticket.
                conn.close()
                headers=dict(headers,Range=f'bytes={offset}-{end}')
        except (OSError,http.client.HTTPException):
            if not started:
                try:
                    self.send_error(502)
                except OSError:
                    pass
        finally:
            with self.server.lock:
                self.server.active.pop(self.request,None)
            if conn is not None:
                conn.close()

    do_HEAD=do_GET


class _Gateway(ThreadingHTTPServer):
    def __init__(self):
        self.routes={}
        self.active={}
        self.lock=threading.Lock()
        self.slots=threading.BoundedSemaphore(6)
        super().__init__(('127.0.0.1',0),_Media)
        threading.Thread(target=self.serve_forever,args=(.1,),daemon=True).start()

    def process_request(self,request,address):
        if not self.slots.acquire(False):
            return self.shutdown_request(request)
        request.settimeout(12)
        super().process_request(request,address)

    def process_request_thread(self,*args):
        try:
            super().process_request_thread(*args)
        finally:
            self.slots.release()

    def register(self,relay,path):
        name=secrets.token_urlsafe(32)+Path(path).suffix
        with self.lock:
            self.routes['/'+name]=(relay,path)
        return name

    def revoke(self,name):
        if name:
            with self.lock:
                self.routes.pop('/'+name,None)
                sockets=[sock for client,(route,upstream) in self.active.items()
                         if route=='/'+name for sock in (client,upstream)]
            for sock in sockets:
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass


class Local:
    def __init__(self, card, device, kind='hdmi'):
        self.kind=kind
        self.temp = tempfile.TemporaryDirectory(prefix='sb-mpv-')
        self.root = Path(self.temp.name).resolve()
        try:
            self.gateway = _Gateway()
        except BaseException:
            self.temp.cleanup()
            raise
        try:
            self.engine = Engine(self.root, Output(kind,card,device),stream_port=self.gateway.server_port)
        except BaseException:
            self.gateway.shutdown()
            self.gateway.server_close()
            self.temp.cleanup()
            raise
        self.uri = self.file = self.pending = None
        self.duration_hint = self.next_duration_hint = 0
        self.started = False
        self.checkpoint=None
        self.recovered=False

    def close(self):
        self._revoke()
        self.engine.close()
        self.gateway.shutdown()
        self.gateway.server_close()
        self.temp.cleanup()

    def _revoke(self):
        self.gateway.revoke(self.file)
        if self.pending:
            self.gateway.revoke(self.pending[0])
        self.uri = self.file = self.pending = None
        self.duration_hint = self.next_duration_hint = 0
        self.started = False
        self.checkpoint=None
        self.recovered=False

    def clear(self):
        self._revoke()
        self.engine.stop()

    def _source(self,relay,uri,pattern):
        path = uri.removeprefix(relay.origin)
        if uri != relay.origin + path or not pattern.fullmatch(path):
            raise ValueError
        if Path(path).suffix not in ('.flac','.mp3','.opus','.wav'):
            raise upnp.FormatError('Format')
        return path

    def load(self, relay, uri, pattern):
        path=self._source(relay,uri,pattern)
        self.clear()
        self.file,self.uri=self.gateway.register(relay,path),uri

    def _next(self,relay,uri,pattern):
        if not self.started:
            raise ValueError
        path=self._source(relay,uri,pattern) if uri else None
        name=self.gateway.register(relay,path) if path else None
        try:
            self.engine.set_next(self.file,name)
        except EngineError:
            self.gateway.revoke(name)
            raise
        if self.pending:
            self.gateway.revoke(self.pending[0])
        self.pending=(name,uri) if name else None

    def _state(self):
        info=self.engine.state()
        if self.kind!='hdmi' or not self.started:
            return info
        now=time.monotonic()
        if info['state']=='playing':
            if info['positionMs']>0:
                current=self.pending[0] if info['index']==1 and self.pending else self.file
                self.checkpoint=(current,info['positionMs'],info['durationMs'],now)
        elif info['state']=='paused':
            self.checkpoint=None
        elif info['state']=='error' and self.checkpoint and not self.recovered:
            name,ms,duration,stamp=self.checkpoint
            if name==self.file and now-stamp<12 and duration and ms<duration-2000:
                self.recovered=True
                print('HDMI · erreur mpv, reprise unique à',ms,'ms',flush=True)
                self.engine.play([name],resume_ms=ms)
                if self.pending:
                    self.engine.set_next(name,self.pending[0])
                return dict(info,state='loading',positionMs=ms,index=0)
        return info

    def projection(self):
        """Read mpv without promoting a preloaded item or disclosing the stream URL."""
        if not self.started or not self.uri:
            return None
        try:
            info = self._state()
        except EngineError:
            return None
        if info['state'] not in ('playing', 'paused') or info['index'] not in (0, 1):
            return None
        uri = self.pending[1] if self.pending and info['index'] == 1 else self.uri
        return dict(stream=hashlib.sha256(uri.encode()).hexdigest(),
                    playing=info['state'] == 'playing', positionMs=info['positionMs'])

    def execute(self, relay, action, args, pattern):
        try:
            if action=='GetProtocolInfo':
                return {'Sink':'http-get:*:audio/flac:*,http-get:*:audio/mpeg:*,http-get:*:audio/ogg:*'}
            if action in ('GetVolume','SetVolume','GetMute','SetMute'):
                if args.get('Channel') != 'Master':
                    raise ValueError('Canal invalide')
                if action == 'GetVolume':
                    return {'CurrentVolume': str(self.engine.volume())}
                if action == 'GetMute':
                    return {'CurrentMute': str(int(self.engine.mute()))}
                if action == 'SetVolume':
                    value = args.get('DesiredVolume')
                    if not isinstance(value, str) or not re.fullmatch('100|[1-9]?[0-9]', value):
                        raise ValueError('Volume invalide')
                    self.engine.volume(int(value))
                else:
                    value = args.get('DesiredMute')
                    if value not in ('0','1'):
                        raise ValueError('Sourdine invalide')
                    self.engine.mute(value == '1')
                return {}
            if action=='SetNextAVTransportURI':
                # Older Cores cannot notify us about removed queue entries.
                if args.get('Preload')!='1':
                    raise ValueError
                self._next(relay,args['NextURI'],pattern)
                self.next_duration_hint=_duration_ms(args.get('NextURIMetaData'))
            elif action=='SetAVTransportURI':
                self.load(relay,args['CurrentURI'],pattern)
                self.duration_hint=_duration_ms(args.get('CurrentURIMetaData'))
            elif action=='Stop':
                self.clear()
            elif action=='Play' and self.file:
                if self.started and self.engine.state()['state'] not in ('ended','idle','error'):
                    self.engine.pause(False)
                else:
                    resume=args.get('ResumeMs',0)
                    if type(resume) is not int or not 0<=resume<86400000:
                        raise ValueError
                    self.engine.play([self.file],resume_ms=resume)
                    self.started=True
                    if resume:
                        return dict(StartedMs=str(resume))
            elif action=='Pause' and self.started:
                self.engine.pause()
                self.checkpoint=None
            elif action=='Seek' and self.started and args['Unit'] in ('REL_TIME','ABS_TIME'):
                if not re.fullmatch(r'[0-9]{2,4}:[0-5][0-9]:[0-5][0-9]',args['Target']):
                    raise ValueError
                h,m,s=map(int,args['Target'].split(':'))
                self.checkpoint=None
                self.engine.seek((3600*h+60*m+s)*1000)
            elif action in ('GetTransportInfo','GetPositionInfo'):
                info=self._state()
                if self.pending and info['index']==1 and info['state'] in ('playing','paused'):
                    self.recovered=False
                    self.gateway.revoke(self.file)
                    self.file,self.uri=self.pending
                    self.pending=None
                    self.duration_hint,self.next_duration_hint=self.next_duration_hint,0
                duration=info.get('durationMs') or getattr(self,'duration_hint',0)
                position=max(0,info['positionMs'])
                if duration:
                    position=min(duration,position)
                fields=dict(TrackURI=self.uri or '',RelTime=clock(position),TrackDuration=clock(duration))
                if self.kind=='airplay':
                    fields.update(AbsTime=clock(position),Track='1',PositionMs=str(position),DurationMs=str(duration))
                if action=='GetTransportInfo':
                    fields.update(CurrentTransportState={'playing':'PLAYING','loading':'TRANSITIONING',
                                  'paused':'PAUSED_PLAYBACK'}.get(info['state'],'STOPPED'),
                                  CurrentTransportStatus='ERROR_OCCURRED' if info['state']=='error' else 'OK')
                return fields
            else:
                raise ValueError
            return {}
        except EngineError as exc:
            raise ValueError('mpv indisponible') from exc
