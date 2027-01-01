"""SupraBox Linux relay. Standard library only, no music directory or shell access."""
import argparse
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import ssl
import stat
import sys
import threading
import time
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

import upnp

TICKET = re.compile(r'/listen/cast/[a-zA-Z0-9_-]{43}\.[a-z0-9]{1,8}')
ACTIONS = {'HKStep','GetProtocolInfo', 'GetTransportInfo', 'GetPositionInfo', 'Play', 'Stop',
           'Pause', 'SetAVTransportURI', 'SetNextAVTransportURI', 'Seek',
           'GetVolume', 'SetVolume', 'GetMute', 'SetMute'}
FIELDS = {'Sink', 'CurrentTransportState', 'CurrentTransportStatus', 'TrackDuration',
          'RelTime', 'AbsTime', 'TrackURI','CurrentVolume','CurrentMute'}


class Relay:
    def __init__(self, server, token, bind, port, receivers, local=None):
        url = urlsplit(server)
        if (url.scheme != 'https' or not url.hostname or url.username is not None
                or url.path not in ('', '/') or url.query or url.fragment):
            raise ValueError('Origine HTTPS requise')
        if not re.fullmatch(r'[0-9a-f]{32}\.[0-9a-f]{64}', token):
            raise ValueError('Identifiant de relais invalide')
        self.host, self.port = url.hostname, url.port or 443
        self.auth = 'Bearer ' + token
        self.bind = bind
        self.origin = f'http://{bind}:{port}'
        receivers = tuple(receivers)
        self.allowed = set(receivers)
        if bind in self.allowed or len(receivers) != len(self.allowed):
            raise ValueError('Chaque récepteur et le relais doivent avoir une adresse distincte.')
        for ip in self.allowed | {bind}:
            upnp.lan('http://' + ip, ip)
        self.sender = self.airkey = None
        self.airlevels = {}
        self.local = local
        self.next_projection = 0
        self._idle_connection = None
        if (not self.allowed and not local) or not 1024 <= port <= 65535:
            raise ValueError('Récepteur et port local requis')
        self.devices = {}
        self.tickets = {}
        self.stopping = set()
        self.upcoming = {}
        self.lock = threading.Lock()

    def connect(self):
        return http.client.HTTPSConnection(self.host, self.port, timeout=10)

    def poll(self, reply):
        # Keep the TV current even when the controlling browser goes to sleep.
        # Never delay a command reply for telemetry.
        if self.local and not reply and time.monotonic() >= self.next_projection:
            self.next_projection = time.monotonic() + 2
            frame = self.local.projection()
            if frame:
                reply = dict(projection=frame)
        # Reuse only between empty polls. Never risk losing a command response
        # on a stale connection after spending time talking to a receiver.
        conn, self._idle_connection = self._idle_connection, None
        reused = conn is not None
        if not reused:
            conn = self.connect()
        try:
            # Keep two attempts within Core's six-second presence window.
            if self.local and self.local.file:
                conn.timeout=2.4
                if conn.sock:
                    conn.sock.settimeout(conn.timeout)
            conn.request('POST', '/api/v1/relay/poll', json.dumps(dict(reply, origin=self.origin)),
                         {'Authorization': self.auth, 'Content-Type': 'application/json'})
            response = conn.getresponse()
            if response.status == 204:
                response.read()
                if not response.will_close:
                    self._idle_connection = conn
                return None
            if response.status != 200:
                if response.status in (502,503,504):
                    raise ConnectionError('Passerelle temporairement indisponible')
                raise upnp.Error('Connexion au serveur refusée')
            raw = response.read(65537)
            if len(raw) > 65536:
                raise ValueError
            job = json.loads(raw)
            if not isinstance(job, dict) or not re.fullmatch('[a-f0-9]{32}', str(job.get('id'))):
                raise ValueError
            return job
        except (BrokenPipeError, ConnectionResetError, http.client.RemoteDisconnected):
            if reused and 'id' not in reply:
                return None
            raise
        finally:
            if self._idle_connection is not conn:
                conn.close()

    def revoke(self, ip):
        with self.lock:
            self.stopping.discard(ip)
            self.tickets.pop(ip, None)
            self.upcoming.pop(ip, None)

    def permits(self, ip, path):
        with self.lock:
            return any(p and path in (p, upnp.art_uri(p))
                       for p in (self.tickets.get(ip), self.upcoming.get(ip)))

    def execute(self, job):
        action = job['action']
        if action == 'discover':
            devices = upnp.search(allowed=self.allowed, interface=self.bind) if self.allowed else []
            found = {hashlib.sha256(d['control'].encode()).hexdigest()[:32]: d
                     for d in devices if d['ip'] in self.allowed}
            ips = [d['ip'] for d in found.values()]
            ambiguous = {ip for ip in ips if ips.count(ip)>1}
            for ip in ambiguous:
                self.revoke(ip)
            self.devices = {k:d for k,d in found.items() if d['ip'] not in ambiguous}
            if self.local:
                self.devices['0'*32]=dict(name='SupraBox · HDMI', ip=self.bind, manager=True, rendering=True)
            if self.local:
                import bridge_airplay
                target=bridge_airplay.discover()
                if target and target[1]['ip'] not in self.allowed | {self.bind}:
                    self.devices[target[0]]=target[1]
                if self.sender:
                    self.devices[self.airkey]=self.airdevice
            return [dict(id=k, **({'airplay':True} if d.get('airplay') else {}), name=d['name'], ip=d['ip'], **({'prepareHDMI':True} if k=='0'*32 and self.local.kind=='hdmi' else {}), **({'volumeStep':5,'batchVolume':True} if k=='0'*32 or d.get('airplay') else {}), manager='manager' in d, rendering='rendering' in d,relativeHK=bool(d.get('relativeHK')))
                    for k, d in self.devices.items()]
        device = self.devices[job['device']]
        if action=='PrepareHDMI' and self.local and self.local.kind=='hdmi' and job['device']=='0'*32:
            import bridge_volume
            tv = job['args']['tv']
            avr = job['args']['avr']
            if type(tv) is not bool or type(avr) is not bool or not (tv or avr):
                raise ValueError
            return {'ready':'1' if bridge_volume.prepare_hdmi(tv,avr) else '0'}
        if action=='BridgeVolume' and self.local and (job['device']=='0'*32 or device.get('airplay')):
            import bridge_volume
            steps=job['args'].get('steps')
            if device.get('airplay'):
                if not self.sender:
                    if steps==0:
                        return dict(level='65',via='mpv',idle='1')
                    raise ValueError
                if job['device']!=self.airkey:
                    raise ValueError
                return self.sender.volume(steps)
            result = bridge_volume.level(self.local.engine,steps,self.local.kind=='hdmi')
            if steps == 0:
                result['CurrentMute'] = str(int(self.local.engine.mute()))
            return result
        if action not in ACTIONS:
            raise ValueError
        args = job['args']
        if self.local and job['device']=='0'*32:
            return self.local.execute(self,action,args,TICKET)
        if device.get('airplay'):
            import bridge_airplay
            if action=='GetProtocolInfo':
                return {'Sink':'http-get:*:audio/flac:*,http-get:*:audio/mpeg:*,http-get:*:audio/ogg:*'}
            if action=='Stop':
                self.close_sender()
                return {}
            if action=='SetAVTransportURI' and not self.sender:
                if bridge_airplay.discover() != (job['device'],device):
                    raise ValueError
                self.airkey,self.airdevice=job['device'],device
                levels=self.airlevels.setdefault(self.airkey,dict(raw=19660,software=65,mute=False))
                self.sender=bridge_airplay.Sender(device['ip'],device['port'],levels)
            if not self.sender or job['device']!=self.airkey:
                raise ValueError
            try:
                result=self.sender.local.execute(self,action,args,TICKET)
                if action=='SetMute':
                    self.sender.levels['mute']=args['DesiredMute']=='1'
            except Exception:
                if action in ('Play','SetAVTransportURI'):
                    self.close_sender()
                raise
            if action=='GetTransportInfo' and result['CurrentTransportState']=='STOPPED':
                self.close_sender()
            return result
        if action=='HKStep':
            return upnp.hk_step(device,args['step'])
        if action == 'GetProtocolInfo':
            device = device['manager']
        if action in ('GetVolume','SetVolume','GetMute','SetMute'):
            device = device['rendering']
            values = dict(Channel='Master')
            if action.startswith('Set'):
                field='Desired'+action[3:]
                value=args[field]
                if not isinstance(value,str) or not re.fullmatch('0|1' if field=='DesiredMute' else '100|[1-9]?[0-9]',value):
                    raise ValueError
                values[field]=value
            args=values
        elif action in ('SetAVTransportURI','SetNextAVTransportURI'):
            field='NextURI' if action=='SetNextAVTransportURI' else 'CurrentURI'
            uri = args[field]
            path = uri.removeprefix(self.origin)
            if not TICKET.fullmatch(path) or uri != self.origin + path:
                raise ValueError
            # Reconstruct DIDL locally. Never pass through URLs or arbitrary XML.
            raw = args[field+'MetaData']
            if '<!' in raw or len(raw) > 8192:
                raise ValueError
            doc = ET.fromstring(raw)
            res = doc.find('.//{*}res')
            mime = res.attrib['protocolInfo'].split(':')[2]
            if not re.fullmatch('(?:audio|application)/[a-zA-Z0-9.+-]+', mime):
                raise ValueError
            h, m, s = res.attrib['duration'].split(':')
            duration = int(h)*3600 + int(m)*60 + float(s)
            info = upnp.metadata(uri, mime, doc.findtext('.//{*}title','')[:512], duration,
                                 int(res.attrib['size']), 'DLNA.ORG_CI=1' in res.attrib['protocolInfo'])
            args = {field:uri,field+'MetaData':info}
            with self.lock:
                ip=device['ip']
                if field=='NextURI':
                    self.upcoming[ip]=path
                else:
                    self.upcoming.pop(ip,None)
                    self.stopping.discard(ip)
                    self.tickets[ip]=path
        elif action == 'Seek':
            if args['Unit'] not in ('ABS_TIME','REL_TIME') or not re.fullmatch(r'\d{2,4}:\d\d:\d\d', args['Target']):
                raise ValueError
            args = dict(Unit=args['Unit'], Target=args['Target'])
        else:
            args = {'Speed': 1} if action == 'Play' else {}
        try:
            result = upnp.soap(device, action, **args)
        except Exception as exc:
            # Renderers may fetch synchronously inside SetURI. Withdraw the
            # provisional URL immediately on failure, including its artwork.
            if action=='SetNextAVTransportURI':
                with self.lock:
                    self.upcoming.pop(device['ip'], None)
            elif action=='SetAVTransportURI' or (action=='Play' and isinstance(exc,upnp.Error)):
                self.revoke(device['ip'])
            raise
        # On the AVR a Stop acknowledgement can precede the end of buffering.
        if action=='Stop' and device.get('relativeHK'):
            with self.lock:
                self.stopping.add(device['ip'])
        if ((action=='Stop' and not device.get('relativeHK')) or
                (action=='GetTransportInfo' and device['ip'] in self.stopping
                 and result.get('CurrentTransportState') in ('STOPPED','NO_MEDIA_PRESENT'))):
            self.revoke(device['ip'])
        elif action=='GetPositionInfo':
            with self.lock:
                ip=device['ip']
                if ip in self.upcoming and result.get('TrackURI')==self.origin+self.upcoming[ip]:
                    self.tickets[ip]=self.upcoming.pop(ip)
        return {k: v[:16384] for k, v in result.items() if k in FIELDS}

    def close_sender(self):
        if self.sender:
            self.sender.close()
            self.sender=self.airkey=None

    def _poll_once(self, reply):
        # A response may have reached Core. Never repeat a command or its reply.
        try:
            return self.poll(reply)
        except (ssl.SSLError, http.client.InvalidURL):
            raise
        except (ConnectionError, TimeoutError, http.client.IncompleteRead) as exc:
            if not self.local or not self.local.file:
                raise
            print('Contact HDMI interrompu :', type(exc).__name__, file=sys.stderr)
            # One fresh authenticated poll only. Refusal or another failure
            # falls through to the normal fail-closed cleanup in run().
            return self.poll({})

    def run(self):
        reply = {}
        active_until = 0
        while True:
            try:
                answered = bool(reply)
                job = self._poll_once(reply)
                reply = {}
                if not job:
                    # The next transport command often depends on this reply.
                    # Give Core one fast follow-up, then resume normal polling.
                    active = time.monotonic() < active_until
                    time.sleep(.04 if answered else .16 if active else 2)
                    continue
                active_until = time.monotonic() + 8
                reply = {'id': job['id']}
                try:
                    reply['result'] = self.execute(job)
                except upnp.UnsupportedNext:
                    reply['error'] = 'unsupportedNext'
                except upnp.UnsupportedSeek:
                    reply['error'] = 'seek'
                except upnp.PlayRefused:
                    reply['error'] = 'play701'
                except upnp.FormatError:
                    reply['error'] = 'format'
                except (upnp.Error, OSError, RuntimeError, http.client.HTTPException, ET.ParseError,
                        ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError):
                    reply['error'] = 'receiver'
            except (OSError, http.client.HTTPException, upnp.Error, ValueError) as exc:
                reply = {}
                print('Échec du contact Core :', type(exc).__name__, file=sys.stderr)
                self.close_sender()
                if self.local and self.local.file:
                    self.local.clear()
                print('Serveur inaccessible ou accès refusé. Nouvel essai dans 5 s.', file=sys.stderr)
                time.sleep(5)


class Media(BaseHTTPRequestHandler):
    def end_headers(self):
        self.send_header('Cache-Control', 'private, no-store')
        super().end_headers()

    def log_message(self, *args):
        pass  # Never log a playback ticket.

    def do_GET(self):
        relay = self.server.relay
        ip = self.client_address[0]
        if not relay.permits(ip,self.path):
            return self.send_error(404)
        headers = {'Authorization': relay.auth}
        if 'Range' in self.headers:
            if not re.fullmatch(r'bytes=(?:\d{1,20}-\d{0,20}|-\d{1,20})', self.headers['Range']):
                return self.send_error(416)
            headers['Range'] = self.headers['Range']
        if self.headers.get('getcontentFeatures.dlna.org') == '1':
            headers['getcontentFeatures.dlna.org'] = '1'
        conn = relay.connect()
        started = False
        try:
            conn.request(self.command, self.path, headers=headers)
            response = conn.getresponse()
            if response.status not in (200, 206, 416) or not relay.permits(ip,self.path):
                return self.send_error(404)
            started = True
            self.send_response(response.status)
            for name in ('Content-Type', 'Content-Length', 'Content-Range', 'Accept-Ranges',
                         'transferMode.dlna.org', 'contentFeatures.dlna.org'):
                value = response.getheader(name)
                if value and value.isprintable():
                    self.send_header(name, value)
            self.end_headers()
            if self.command == 'GET' and response.status != 416:
                while data := response.read(65536):
                    if not relay.permits(ip,self.path):
                        break
                    self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            if not started:
                self.send_error(502)
        finally:
            conn.close()

    do_HEAD = do_GET


class LocalServer(ThreadingHTTPServer):
    slots = threading.BoundedSemaphore(12)

    def verify_request(self, request, address):
        request.settimeout(15)
        return address[0] in self.relay.allowed and self.slots.acquire(False)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.slots.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--server', required=True)
    parser.add_argument('--bind', required=True)
    parser.add_argument('--port', type=int, default=8791)
    parser.add_argument('--receiver', action='append', default=[])
    parser.add_argument('--credential', required=True)
    parser.add_argument('--audio-card')
    parser.add_argument('--audio-kind',choices=('hdmi','usb'),default='hdmi')
    parser.add_argument('--audio-device',type=int,default=0)
    args = parser.parse_args()
    local = None
    if args.audio_card:
        from bridge_audio import Local
        local = Local(args.audio_card,args.audio_device,args.audio_kind)
        import atexit
        atexit.register(local.close)
    with os.fdopen(os.open(args.credential, os.O_RDONLY | os.O_NOFOLLOW), 'r') as f:
        mode = os.fstat(f.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_mode & 0o077 or mode.st_uid != os.getuid():
            parser.error('Fichier personnel en mode 0600 requis')
        relay = Relay(args.server, f.read(128).strip(), args.bind, args.port, args.receiver,local)
    if local:
        atexit.register(relay.close_sender)
        from bridge_pair import announce
        announce(relay.host, relay.port, relay.auth)
    if not relay.allowed:
        return relay.run()
    with LocalServer((relay.bind, args.port), Media) as server:
        server.relay = relay
        threading.Thread(target=server.serve_forever, daemon=True).start()
        relay.run()


if __name__ == '__main__':
    main()
