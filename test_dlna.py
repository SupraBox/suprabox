"""Real SOAP over loopback, fake SSDP and library. No packets leave the container."""
import http.client
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import socket
import tempfile
import threading
from unittest.mock import patch, MagicMock
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

from PIL import Image
import catalog
import dlna
import dlna_audio
from mutagen.mp3 import MP3
import pipeline as m
import session_fixture
import server

ip = '192.168.10.8'
url = 'http://'+ip+':1400/device.xml'
base = 'http://192.168.10.2:8788'
actions = []
faults = []
play_faults = []
uris = []
kind = 'urn:schemas-upnp-org:service:AVTransport:1'
manager_kind = 'urn:schemas-upnp-org:service:ConnectionManager:1'


class Receiver(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,text,status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        assert self.path in ('/device.xml','/mp3.xml')
        manager = '' if self.path=='/device.xml' else (
            f'<service><serviceType>{manager_kind}</serviceType><controlURL>/formats</controlURL></service>')
        self.reply(f"""<root xmlns="urn:schemas-upnp-org:device-1-0"><device>
            <deviceType>{dlna.RENDERER}</deviceType><friendlyName>Salon</friendlyName>
            <serviceList><service><serviceType>{kind}</serviceType>
            <controlURL>/control</controlURL></service>{manager}<service><serviceType>urn:schemas-upnp-org:service:RenderingControl:1</serviceType>
            <controlURL>/sound</controlURL></service></serviceList></device></root>""")

    def do_POST(self):
        assert not self.headers.get('Authorization')
        if self.path=='/formats':
            assert self.headers['SOAPAction']==f'"{manager_kind}#GetProtocolInfo"'
            assert b'InstanceID' not in self.rfile.read(int(self.headers['Content-Length']))
            return self.reply('<Envelope><Body><GetProtocolInfoResponse><Sink>http-get:*:audio/mpeg:*</Sink></GetProtocolInfoResponse></Body></Envelope>')
        assert self.path=='/control'
        root = ET.fromstring(self.rfile.read(int(self.headers['Content-Length'])))
        cmd = root[0][0]
        action = cmd.tag.split('}')[1]
        assert self.headers['SOAPAction']==f'"{kind}#{action}"'
        actions.append(action)
        values = ''
        if action=='SetAVTransportURI':
            uri = cmd.findtext('CurrentURI')
            assert uri.startswith(base+'/listen/cast/') and uri.endswith(('.opus','.mp3','.wma','.flac'))
            didl=ET.fromstring(cmd.findtext('CurrentURIMetaData'))
            assert didl.find('.//{*}res').text==uri
            assert didl.find('.//{*}albumArtURI').text==uri+'.jpg'
            uris.append(urlsplit(uri).path)
            if faults:
                return self.reply(f'<Envelope><Body><Fault><errorCode>{faults.pop()}</errorCode></Fault></Body></Envelope>',500)
        if action=='Play' and play_faults:
            return self.reply(f'<Envelope><Body><Fault><errorCode>{play_faults.pop()}</errorCode></Fault></Body></Envelope>',500)
        if action=='Seek':
            assert cmd.findtext('Target')=='00:00:02'
        if action=='GetTransportInfo':
            last=next((a for a in reversed(actions) if a in ('Pause','Play','Stop')),None)
            state='PAUSED_PLAYBACK' if last=='Pause' else 'PLAYING'
            values = f'<CurrentTransportState>{state}</CurrentTransportState>'
        if action=='GetPositionInfo':
            values = '<RelTime>00:01:02</RelTime><TrackDuration>00:03:00</TrackDuration>'
        self.reply(f'<Envelope><Body><u:{action}Response xmlns:u="{kind}">{values}</u:{action}Response></Body></Envelope>')


client = server.app.test_client()
api = '/listen/dlna'
auth = ('admin',server.password.decode())


def call(action,**args):
    return client.post(api,json=dict(action=action,**args),auth=auth,headers={'X-SupraBox':server.token})


def media(peer=ip):
    return client.get(uris[-1],headers={'Range':'bytes=0-3'},environ_overrides={'REMOTE_ADDR':peer})


def test():
    assert client.post(api).status_code==401
    assert client.post(api,auth=auth).status_code==403
    assert client.get('/listen/stream/demo').status_code==401
    assert client.get('/listen/cast/missing').status_code==404
    assert call('discover',url=url).status_code==422
    os.environ['DLNA_BASE_URL']=base.removeprefix('http://')
    assert dlna.base()==base
    for invalid in [ip,'localhost:8787','127.0.0.1:8787','https://'+ip,base+'/invalid']:
        os.environ['DLNA_BASE_URL']=invalid
        assert 'DLNA_BASE_URL' in call('discover').json['error']
    os.environ['DLNA_BASE_URL']=base
    for bad in ['http://127.0.0.1','http://169.254.169.254','http://example.org','http://1.1.1.1','http://user@10.0.0.1']:
        assert call('discover',url=bad).status_code==422
    sock = MagicMock()
    sock.__enter__.return_value = sock
    sock.recvfrom.side_effect = [(('LOCATION: '+url+'\r\n').encode(),(ip,1900)),socket.timeout()]
    with patch.object(dlna.socket,'socket',return_value=sock),patch.object(dlna,'describe',return_value={'control':url}) as describe:
        assert dlna.search()==[{'control':url}]
        describe.assert_called_once_with(url,ip)
        assert [r.args[0].split(b'ST: ')[-1].strip() for r in sock.sendto.call_args_list]==[dlna.RENDERER.encode(),kind.encode()]
        sock.recvfrom.side_effect=[socket.timeout()]
        assert 'Aucune réponse' in call('discover').json['diagnostic']
        def reply(location):
            return (('LOCATION: '+location+'\r\n').encode(),(ip,1900))
        sock.recvfrom.side_effect=[reply('http://127.0.0.1'),socket.timeout()]
        assert 'adresse HTTP' in call('discover').json['diagnostic']
        sock.recvfrom.side_effect=[reply(url),socket.timeout()]
        describe.side_effect=dlna.Error('unsupported')
        assert 'AVTransport' in call('discover').json['diagnostic']
        sock.recvfrom.side_effect=[reply(url),reply(url),reply(url+'2'),socket.timeout()]
        describe.side_effect=lambda location,peer: dict(control=location)
        assert len(dlna.search())==2
    with HTTPServer(('127.0.0.1',0),Receiver) as httpd:
        threading.Thread(target=httpd.serve_forever,daemon=True).start()
        connect = http.client.HTTPConnection
        def loopback(host,port,timeout):
            assert host==ip and port==1400
            return connect('127.0.0.1',httpd.server_port,timeout=timeout)
        with patch.object(http.client,'HTTPConnection',loopback):
            device = call('discover',url=url).json['devices'][0]
            assert device['name']=='Salon'
            assert not dlna._remembered('different-account')
            with patch.object(dlna,'search',side_effect=dlna.Error('SSDP')):
                assert call('discover').json['devices']==[device]
                with patch.object(dlna,'describe',side_effect=dlna.Error('offline')):
                    missing=call('discover').json
                    assert not missing['devices'] and missing['offline'][0]['name']=='Salon'
                    assert 'url' not in missing['offline'][0]
                assert call('discover').json['devices']==[device]
                assert call('forget',key=missing['offline'][0]['key']).json['ok']
                assert not call('discover').json['offline']
            with patch.object(dlna,'search',return_value=[dlna.describe(url)]):
                assert call('discover').json['devices']==[device]
            speaker=dlna.devices[device['id']]['rendering']
            assert speaker['control'].endswith('/sound')
            with patch.object(dlna,'soap',side_effect=[{'CurrentVolume':'12'},{'CurrentMute':'0'},
                        {'CurrentVolume':'12'},{},{'CurrentVolume':'13'},
                        {},{'CurrentMute':'1'}]) as api_sound:
                assert call('sound',device=device['id']).json=={'volume':12,'mute':False}
                assert call('volume',device=device['id'],value='1').json=={'volume':13}
                assert api_sound.call_args_list[3].kwargs==dict(Channel='Master',DesiredVolume='13')
                assert call('mute',device=device['id'],value='1').json=={'mute':True}
            receiver=dlna.devices[device['id']]
            receiver['relativeHK']=True
            with patch.object(dlna,'soap',return_value={'CurrentMute':'0','CurrentVolume':'0'}) as av, patch('upnp.socket.create_connection') as connect_avr:
                assert call('sound',device=device['id']).json=={'mute':False,'relative':True}
                for step,key in [('1',b'volume-up'),('-1',b'volume-down')]:
                    assert call('volume',device=device['id'],value=step).json=={'relative':True}
                    connect_avr.assert_called_with((ip,10025),timeout=2)
                    assert key in connect_avr.return_value.__enter__.return_value.sendall.call_args.args[0]
                assert call('volume',device=device['id'],value='50').status_code==400
                assert connect_avr.call_count==2 and av.call_count==3
                assert call('mute',device=device['id'],value='1').json=={'mute':True}
                assert call('sound',device=device['id']).json['mute'] is True
                with patch.object(dlna,'soap',side_effect=dlna.Error('refused')):
                    assert call('mute',device=device['id'],value='0').status_code==422
                assert call('sound',device=device['id']).json['mute'] is True
                assert call('mute',device=device['id'],value='0').json=={'mute':False}
                assert call('mute',device=device['id'],value='0').json['mute'] is False
                assert call('mute',device=device['id'],value='2').status_code==400
                assert [(a.args[1],a.kwargs.get('DesiredMute')) for a in av.call_args_list]==[
                    ('GetVolume',None),('GetMute',None),('GetVolume',None),
                    ('SetMute','1'),('GetMute',None),('GetMute',None),('SetMute','0'),('SetMute','0')]
                def learned():
                    return set(call('compatibility',device=device['id']).json['fallbacks'])
                def reset():
                    assert call('resetCompatibility',device=device['id']).json=={'fallbacks':[]}
                assert learned()=={'volume','mute'}
                assert not dlna._fallbacks(dict(receiver,owner='other'))
                assert not dlna._fallbacks(dict(receiver,udn='other'))
                reset()
                assert call('sound',device=device['id']).json['mute'] is False
                assert not learned()
                assert connect_avr.call_count==2
            with patch.object(dlna,'soap',side_effect=[dict(CurrentVolume='10'),{},dict(CurrentVolume='10'),dict(CurrentVolume='11')]):
                assert call('volume',device=device['id'],value='1').json=={'volume':11}
                assert 'volume' not in learned()
            del receiver['relativeHK']
            with patch.object(dlna,'soap',side_effect=[{},dict(CurrentMute='0'),dict(CurrentMute='1')]):
                assert call('mute',device=device['id'],value='1').json['mute']
                assert not learned()
            path=dlna._receiver_path(receiver['owner']).with_suffix('.pause.json')
            path.write_text('["'+dlna._receiver_key(receiver)+'"]')
            assert learned()=={'pause'}
            reset()
            assert not learned()
            # Simulate accepted preloading followed by EOF on the original URI.
            with patch.object(dlna,'soap') as ctrl:
                demo=dict(device=receiver,uri='source',key='demo',started=dlna.time.monotonic()-60,
                          duration=60,mode='REL_TIME',fetched=True,offset=0,retry=False,
                          until=dlna.time.monotonic()+300,last_progress=58,attempted='second',
                          upcoming=dict(uri='next',key='second'))
                with patch.dict(dlna.sessions,{'demo':demo}):
                    def eof():
                        ctrl.side_effect=[dict(CurrentTransportState='STOPPED'),
                                          dict(TrackURI='source',TrackDuration='00:01:00',RelTime='00:01:00')]
                        assert call('status',session='demo',nextKey='second').json['state']=='STOPPED'
                    eof()
                    assert learned()=={'next'}
                    reset()
                    assert demo['upcoming']['uri']=='next'
                    eof()
                    assert not learned()
                    assert ctrl.call_count==4
                    # The receiver resets its clock after a short FLAC slice.
                    demo.update(resource=Path('track.flac'),mode='segment',offset=143,
                                duration=151.447,started=dlna.time.monotonic()-10)
                    demo.pop('ignore_next_learning',None)
                    def terminal(state='NO_MEDIA_PRESENT',status='OK',duration='00:00:08'):
                        ctrl.side_effect=[dict(CurrentTransportState=state,CurrentTransportStatus=status),
                                          dict(TrackURI='source',TrackDuration=duration,RelTime='00:00:00')]
                        return call('status',session='demo',nextKey='second')
                    demo['last_progress']=2
                    assert terminal(status='ERROR_OCCURRED').status_code==422
                    demo['last_progress']=7
                    assert terminal(duration='00:02:31').json['time']==143
                    demo['started']=dlna.time.monotonic()-6
                    assert terminal().json['time']==143
                    assert not learned()
                    demo['started']-=4
                    assert terminal().json==dict(state='NO_MEDIA_PRESENT',time=151,duration=151)
                    assert learned()=={'next'}
                    assert terminal('STOPPED').json['time']==151
                    assert terminal(status='ERROR_OCCURRED').json['time']==151
                    reset()
            def load():
                return call('load',device=device['id'],key='demo').json['session']
            handle = load()
            assert actions==['SetAVTransportURI','Play']
            def cover(ticket,peer=ip):
                return client.get(ticket+'.jpg',environ_overrides={'REMOTE_ADDR':peer})
            first=uris[-1]
            assert cover(first).status_code==404
            Image.new('RGB',(800,600),'blue').save(m.LIBRARY/'cover.jpg')
            image=cover(first)
            assert image.status_code==200 and image.mimetype=='image/jpeg'
            assert image.data.startswith(b'\xff\xd8') and image.cache_control.no_store
            assert not dlna.sessions[handle]['fetched']
            assert cover(first,'192.168.10.9').status_code==404
            with patch.dict(dlna.sessions[handle],allowed=lambda *_:False):
                assert cover(first).status_code==404
            with patch.object(dlna,'soap',return_value={}) as nxt:
                session=dlna.sessions[handle]
                dlna.prepare_next(session,'demo',lambda key:(session['resource'],session['mime']))
                assert nxt.call_args.args[1]=='SetNextAVTransportURI'
                uri=nxt.call_args.kwargs['NextURI']
                info=ET.fromstring(nxt.call_args.kwargs['NextURIMetaData'])
                assert info.find('.//{*}albumArtURI').text==uri+'.jpg'
                assert cover(urlsplit(uri).path).data==image.data
                assert not session['upcoming']['fetched']
                assert client.get(urlsplit(uri).path,environ_overrides={'REMOTE_ADDR':ip}).status_code==200
                nxt.side_effect=[dict(CurrentTransportState='PLAYING'),dict(TrackURI=uri)]
                assert call('status',session=handle,nextKey='demo').json['advanced']
                assert media().status_code==404
                assert cover(first).status_code==404
                uris.append(urlsplit(uri).path)
                assert cover(uris[-1]).status_code==200
            assert media('192.168.10.9').status_code==404
            assert media().status_code==206 and media().data==b'OggS'
            assert call('status',session=handle).json==dict(time=62,duration=180,state='PLAYING')
            for action in ('pause','play','seek','stop'):
                assert call(action,session=handle,time=2).status_code==200
            assert media().status_code==404
            handle = load()
            dlna.sessions[handle]['until']=0
            assert cover(uris[-1]).status_code==404
            assert media().status_code==404
            for errors,expected in [(['716'],1),(['714','714'],2),(['704'],2)]:
                faults.extend(errors)
                count=len(uris)
                response=call('load',device=device['id'],key='demo')
                assert len(uris)==count+expected
                assert response.status_code==(200 if errors==['704'] else 422)
                if response.status_code==200:
                    assert response.json['output'].startswith('MP3')
                    dlna.expire(response.json['session'])
            with patch.object(dlna,'soap',side_effect=socket.timeout()) as failed:
                assert call('load',device=device['id'],key='demo').status_code==502
                assert failed.call_count==1
            # A device may accept the URI, fetch its first bytes, then stop.
            mp3_device = call('discover',url=url.replace('device.xml','mp3.xml')).json['devices'][0]
            assert mp3_device['id']==device['id']
            target = dlna.devices[device['id']]
            auto = load()
            assert uris[-1].endswith('.mp3') and not dlna.sessions[auto]['retry']
            dlna.expire(auto)
            native = call('load',device=device['id'],key='demo',profile='native').json['session']
            assert uris[-1].endswith('.opus')
            for types in ('audio/ogg','audio/*','*','audio/opus'):
                with patch.object(dlna,'soap',return_value={'Sink':f'http-get:*:audio/mpeg:*,http-get:*:{types}:*'}):
                    assert dlna.supports(dlna.sink_types(target),m.LIBRARY/'demo.opus')
            with patch.object(dlna,'soap',side_effect=socket.timeout()):
                assert not dlna.sink_types(target)
            del target['manager']
            original_soap = dlna.soap
            stopped = {'CurrentTransportState':'STOPPED'}
            def report(handle,action='status',info=stopped,pos=None):
                def state(peer,cmd,**kw):
                    if cmd=='GetTransportInfo':return info
                    if cmd=='GetPositionInfo':return pos or {'RelTime':'00:00:00'}
                    return original_soap(peer,cmd,**kw)
                with patch.object(dlna,'soap',side_effect=state):
                    return call(action,session=handle)
            assert media().status_code==206
            dlna.sessions[native]['started']-=7
            assert not report(native).json.get('fallback')
            handle = load()
            assert report(handle).json['starting']
            active=dlna.sessions[handle]
            active['started']-=2
            own=dict(TrackURI=active['uri'],RelTime='00:00:00')
            plays=actions.count('Play')
            assert report(handle,pos=own).json['starting']
            assert report(handle,pos=own).json['starting']
            assert actions.count('Play')==plays+1
            with patch.object(dlna,'soap',side_effect=[dlna.Error('busy'),stopped,own,{}]) as transient:
                dlna._play_loaded(active)
                assert [c.args[1] for c in transient.call_args_list]==['Play','GetTransportInfo','GetPositionInfo','Play']
            dlna.sessions[handle]['started']-=7
            assert not report(handle).json.get('fallback')
            assert media().status_code==206
            assert report(handle).json['fallback']
            retry = report(handle,'fallback').json
            assert retry['output'].startswith('MP3') and retry['reason']
            assert report(handle,'fallback').status_code==422
            assert media().status_code==206
            dlna.sessions[retry['session']]['started']-=7
            assert not report(retry['session']).json.get('fallback')
            for state in ('pause','advanced','changed','error'):
                handle = load()
                assert media().status_code==206
                dlna.sessions[handle]['started']-=7
                if state=='pause':
                    assert call('pause',session=handle).status_code==200
                elif state=='advanced':
                    report(handle,info={'CurrentTransportState':'PLAYING'},pos={'RelTime':'00:00:02'})
                elif state=='changed':
                    assert report(handle,'fallback',pos={'TrackURI':'other'}).status_code==422
                    continue
                else:
                    assert report(handle,info={'CurrentTransportStatus':'ERROR_OCCURRED'}).json['fallback']
                    assert report(handle,'fallback',info={'CurrentTransportState':'PLAYING'},pos={'RelTime':'00:00:01'}).json['time']==1
                assert not report(handle).json.get('fallback')
            dlna.expire(handle)
            # Real converted media, no receiver on the network.
            assert call('load',device=device['id'],key='demo',profile='wma').status_code==422
            with patch.object(dlna,'sink_types',return_value={'audio/x-ms-wma'}):
                wma=call('load',device=device['id'],key='demo',profile='wma').json
            assert wma['output']=='WMA 192 kb/s' and wma['duration']==10
            assert media().status_code==206 and media().mimetype=='audio/x-ms-wma'
            def seek_test(h):
                units=[]
                def limited(peer,cmd,**kwargs):
                    if cmd=='GetPositionInfo':return {'AbsTime':'00:00:01','TrackDuration':'00:00:00'}
                    if cmd=='Seek':
                        units.append(kwargs['Unit'])
                        raise dlna.UnsupportedSeek('unsupported')
                    return original_soap(peer,cmd,**kwargs)
                with patch.object(dlna,'soap',side_effect=limited):
                    assert call('status',session=h).json['duration']==10
                    before=uris[-1]
                    jump=call('seek',session=h,time=4)
                    assert jump.json==dict(mode='segment',time=4),jump.json
                    assert units==['REL_TIME','ABS_TIME']
                    assert client.get(before,environ_overrides={'REMOTE_ADDR':ip}).status_code==404
                    assert cover(before).status_code==404
                    assert cover(uris[-1]).data==image.data
                    assert media().status_code==206
                    assert call('status',session=h).json['time']==5
                    cut=dlna.sessions[h]['part']
                    assert call('seek',session=h,time=2).json['mode']=='segment'
                    assert not cut.exists() and abs(dlna_audio.duration(dlna.sessions[h]['part'])-8)<1.5
                    assert call('seek',session=h,time=0).json['mode']=='segment'
                    assert dlna.sessions[h]['part']==dlna.sessions[h]['resource']
                    assert call('seek',session=h,time=9999).status_code==422
                assert call('stop',session=h).status_code==200
            seek_test(wma['session'])
            h=call('load',device=device['id'],key='demo',profile='mp3').json['session']
            seek_test(h)
            h=load()
            with patch.object(dlna,'soap',side_effect=[{},dlna.UnsupportedSeek(),{}]) as seek:
                assert call('seek',session=h,time=2).json['mode']=='ABS_TIME'
                assert seek.call_args.kwargs['Target']=='00:00:02'
            with patch.object(dlna,'soap',side_effect=[{},socket.timeout()]):
                assert call('seek',session=h,time=2).status_code==502
            with patch.object(dlna,'soap',return_value={'TrackURI':'other'}):
                assert call('seek',session=h,time=2).status_code==422
            raw = m.digest(m.LIBRARY/'demo.opus')
            converted = call('load',device=device['id'],key='demo',profile='mp3').json
            assert converted['source']=='OPUS' and '320' in converted['output'], converted
            tmp = Path(dlna.sessions[converted['session']]['temp'].name)/'audio.mp3'
            info = MP3(tmp).info
            assert dlna_audio.compatible(info) and info.bitrate==320000 and info.sample_rate==48000
            assert media().status_code==206 and media().mimetype=='audio/mpeg'
            assert media().headers['Content-Range'].endswith('/'+str(tmp.stat().st_size))
            assert dlna_audio.prepare(tmp) is None
            mp3=m.LIBRARY/'direct.mp3'
            mp3.write_bytes(tmp.read_bytes())
            server.lib.data['files']['direct']=dict(codec='MP3',id='direct',root='library',rel=mp3.name,stamp=catalog.stamp(mp3))
            assert call('stop',session=converted['session']).status_code==200 and not tmp.exists()
            direct=call('load',device=device['id'],key='direct',profile='mp3').json
            assert direct['output']=='MP3 direct' and dlna.sessions[direct['session']]['temp'] is None
            assert media().data==mp3.read_bytes()[:4]
            assert m.digest(m.LIBRARY/'demo.opus')==raw
            master=m.ARCHIVE/'demo.flac'
            m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=10',master])
            files=server.lib.data['files']
            files['demo'].update(n=1,disc=1,channels=1,seconds=1,release='r',recording='a',trackid='')
            files['master']=dict(files['demo'],id='master',root='archive',rel=master.name,codec='FLAC',
                                 rate=44100,bits=16,stamp=catalog.stamp(master))
            server.lib.albums={'album':dict(files=list(files.values()))}
            converted=call('load',device=device['id'],key='demo',profile='mp3').json
            assert converted['source']=='FLAC', converted
            dlna.expire(converted['session'])
            assert media().status_code==404
            with patch.object(dlna,'sink_types',return_value={'audio/ogg','audio/mpeg'}):
                direct=call('load',device=device['id'],key='master',opusKey='demo',mp3Key='direct').json
                assert direct['output']=='FLAC direct',direct
                seek_test(direct['session'])
                assert learned()=={'seek.wma','seek.mp3','seek.flac'},learned()
                with patch.dict(dlna.devices[device['id']],relativeHK=True):
                    with patch.object(dlna,'soap',side_effect=[
                            {'CurrentTransportState':'PLAYING'},{'TrackURI':'other'}]) as foreign:
                        try:
                            dlna._avr_idle({'relativeHK':True},'expected')
                            raise AssertionError('foreign media accepted')
                        except dlna.Error:
                            assert [c.args[1] for c in foreign.call_args_list]==['GetTransportInfo','GetPositionInfo']
                    with patch.object(dlna,'soap',side_effect=[
                            {'CurrentTransportState':'PLAYING'},{'TrackURI':'expected'},{}]) as busy, \
                            patch.object(dlna.time,'monotonic',side_effect=[0,4]):
                        try:
                            dlna._avr_idle({'relativeHK':True},'expected')
                            raise AssertionError('timeout ignored')
                        except dlna.Error:
                            assert busy.call_args.args[1]=='Stop'
                    transport={'state':'STOPPED','uri':'','delay':0}
                    def read_range(uri):
                        with client.get(urlsplit(uri).path,headers={'Range':'bytes=0-3'},
                                        environ_overrides={'REMOTE_ADDR':ip}) as response:
                            if response.status_code==206:
                                assert len(response.data)==4
                            return response.status_code
                    def avr_soap(peer,cmd,**kw):
                        if transport['uri'] and cmd in ('GetTransportInfo','Stop'):
                            assert read_range(transport['uri'])==206, cmd
                        if cmd=='GetTransportInfo':
                            if transport['delay']:
                                transport['delay']-=1
                                return dict(CurrentTransportState='TRANSITIONING')
                            return dict(CurrentTransportState=transport['state'])
                        if cmd=='GetPositionInfo':
                            return dict(TrackURI=transport['uri'],RelTime='00:00:00')
                        if cmd=='Stop':
                            transport.update(state='STOPPED',delay=1)
                        if cmd=='SetAVTransportURI':
                            assert transport['state']=='STOPPED' and not transport['delay']
                            if transport['uri']:
                                assert read_range(transport['uri'])==404
                            transport['uri']=kw['CurrentURI']
                            if not transport.pop('defer_get',False):
                                assert read_range(transport['uri'])==206
                        result=original_soap(peer,cmd,**kw)
                        if cmd=='Play':
                            transport['state']='PLAYING'
                            raise dlna.Error('Play indisponible')
                        return result
                    with patch.object(dlna,'soap',side_effect=avr_soap):
                        loaded=call('load',device=device['id'],key='master').json
                        avr=loaded['session']
                        assert loaded['starting'] and media().data==b'fLaC'
                        assert call('status',session=avr).json['starting']
                        with patch.object(dlna,'soap',side_effect=dlna.upnp.UnsupportedNext()) as refused_next:
                            dlna.prepare_next(dlna.sessions[avr],'first',lambda key:(master,'audio/flac'))
                            assert refused_next.call_count==1
                            assert 'next' in learned()
                        with patch.object(dlna,'soap',side_effect=AssertionError('unexpected preloading')):
                            dlna.prepare_next(dlna.sessions[avr],'master',lambda key:(master,'audio/flac'))
                        assert not dlna.sessions[avr].get('upcoming')
                        count=actions.count('Seek')
                        for t in (6,2,0):
                            old=transport['uri']
                            assert call('seek',session=avr,time=t).json==dict(mode='segment',time=t,starting=True)
                            assert actions[-3:]==['Stop','SetAVTransportURI','Play']
                            assert report(avr,pos={'TrackURI':old}).json['starting']
                            assert media().data==b'fLaC'
                            assert abs(dlna_audio.duration(dlna.sessions[avr]['part'])-(10-t))<.1
                            assert call('status',session=avr).json['starting']
                            assert report(avr,info={'CurrentTransportState':'PLAYING'},pos={'RelTime':'00:00:01'}).json['time']==t+1
                        assert actions.count('Seek')==count
                        end_error=dict(CurrentTransportState='NO_MEDIA_PRESENT',CurrentTransportStatus='ERROR_OCCURRED')
                        end_pos=dict(TrackURI=transport['uri'],RelTime='0:00:10',TrackDuration='0:00:10')
                        assert report(avr,info=end_error,pos=end_pos).status_code==422
                        assert report(avr,info=dict(CurrentTransportState='PLAYING'),
                                      pos=dict(end_pos,RelTime='0:00:03')).json['time']==3
                        for clock in (dict(RelTime='0:00:06'),dict(RelTime='0:00:06',TrackDuration='0:00:06'),
                                      dict(TrackDuration=''),dict(TrackURI='')):
                            assert report(avr,info=end_error,pos={**end_pos,**clock}).status_code==422
                        assert report(avr,info=end_error,pos=end_pos).json==dict(
                            state='NO_MEDIA_PRESENT',time=10,duration=10)
                        playing=dict(CurrentTransportState='PLAYING')
                        zero=dict(end_pos,RelTime='0:00:00')
                        active=dlna.sessions[avr]
                        active['started']-=15
                        assert report(avr,info=playing,pos=zero).json['state']=='PLAYING'
                        assert 'zero_since' not in active
                        report(avr,info=playing,pos=dict(end_pos,RelTime='0:00:09'))
                        assert report(avr,info=playing,pos=zero).json['state']=='PLAYING'
                        active['zero_since']-=4
                        assert report(avr,info=playing,pos=zero).json==dict(state='STOPPED',time=10,duration=10)
                        assert report(avr,info=playing,pos=dict(end_pos,RelTime='0:00:01')).json['state']=='PLAYING'
                        assert 'zero_since' not in active
                        pauses=[]
                        def pause_soap(peer,cmd,**kw):
                            if cmd=='Pause':
                                pauses.append(peer['udn'])
                                if peer['udn']=='refused':
                                    raise dlna.Error('Pause refusée')
                                return {}
                            result=avr_soap(peer,cmd,**kw)
                            if cmd=='GetPositionInfo':
                                result.update(RelTime='00:00:02')
                            if cmd=='Stop':
                                transport['uri']=''
                            return result
                        with patch.object(dlna,'soap',side_effect=pause_soap):
                            for uid,expected in [('ignored',2),('ignored',5),('refused',7)]:
                                sess=dlna.sessions[avr]
                                sess['device']=dict(sess['device'],udn=uid)
                                previous=sess['uri']
                                if expected==2:
                                    with patch.object(dlna,'soap',side_effect=[{'TrackURI':previous},OSError('offline')]):
                                        assert call('pause',session=avr).status_code==502
                                    assert read_range(previous)==206
                                paused=call('pause',session=avr).json
                                assert paused==dict(state='PAUSED_PLAYBACK',software=True,time=expected),paused
                                assert read_range(previous)==404
                                assert call('status',session=avr).json['time']==expected
                                if expected==2:
                                    expected=3
                                    assert call('seek',session=avr,time=expected).json['software']
                                    assert transport['state']=='STOPPED'
                                with patch.object(dlna,'soap',return_value={'TrackURI':'other'}):
                                    assert call('play',session=avr).status_code==422
                                assert call('status',session=avr).json['time']==expected
                                resumed=call('play',session=avr).json
                                assert resumed==dict(mode='segment',time=expected,starting=True),resumed
                                assert media().data==b'fLaC'
                                assert abs(dlna_audio.duration(sess['part'])-(10-expected))<.1
                            assert pauses==['ignored','refused'],pauses
                            with patch.object(dlna,'soap',return_value={'TrackURI':'other'}) as foreign:
                                assert call('pause',session=avr).status_code==422
                                assert foreign.call_count==1
                        previous=transport['uri']
                        with patch.object(dlna,'_avr_idle',side_effect=dlna.Error('timeout')):
                            assert call('seek',session=avr,time=4).status_code==422
                            assert call('load',device=device['id'],key='master').status_code==422
                            assert read_range(previous)==206
                        for _ in range(int(os.getenv('DLNA_TEST_REPLACEMENTS','3'))):
                            avr=call('load',device=device['id'],key='master').json['session']
                            assert actions[-3:]==['Stop','SetAVTransportURI','Play']
                            assert read_range(previous)==404
                            previous=transport['uri']
                        transport['defer_get']=True
                        assert call('seek',session=avr,time=4).json['mode']=='segment'
                        active=dlna.sessions[avr]
                        assert not active['fetched']
                        failed_pos={'TrackURI':active['uri'],'RelTime':'00:00:00'}
                        error=dict(CurrentTransportState='NO_MEDIA_PRESENT',CurrentTransportStatus='ERROR_OCCURRED')
                        assert report(avr,info=error,pos=failed_pos).json['starting']
                        active['started']-=9
                        transport['state']='TRANSITIONING'
                        assert call('status',session=avr).json['fallback']
                        resumed=call('fallback',session=avr).json
                        assert resumed['offset']==4 and resumed['output'].startswith('MP3')
                        avr=resumed['session']
                        assert media().status_code==206
                        assert abs(dlna_audio.duration(dlna.sessions[avr]['part'])-6)<.2
                        assert report(avr,info={'CurrentTransportState':'PLAYING'},pos={'RelTime':'00:00:02'}).json['time']==6
                        assert call('stop',session=avr).status_code==200
                        assert read_range(transport['uri'])==404
                        for profile in ('native','auto'):
                            transport.update(uri='',delay=0,state='STOPPED')
                            play_faults.append('701')
                            with patch.object(dlna_audio,'prepare',side_effect=AssertionError('unexpected MP3')):
                                refused=call('load',device=device['id'],key='master',profile=profile)
                            assert refused.status_code==422 and refused.json['code']=='play701',refused.json
                            assert '701' in refused.json['error'] and not play_faults
                            assert read_range(transport['uri'])==404
                        transport.update(uri='',delay=0,state='STOPPED')
                        avr=call('load',device=device['id'],key='master').json['session']
                        transport['state']='STOPPED'
                        dlna.sessions[avr]['started']-=2
                        play_faults.append('701')
                        refused=call('status',session=avr)
                        assert refused.status_code==422 and refused.json['code']=='play701'
                        assert not dlna.sessions[avr]['retry']
                        dlna.expire(avr)
                        transport.update(uri='',delay=0,state='STOPPED')
                        avr=call('load',device=device['id'],key='master').json['session']
                        old=transport['uri']
                        play_faults.append('701')
                        refused=call('seek',session=avr,time=4)
                        assert refused.status_code==422 and refused.json['code']=='play701'
                        assert avr not in dlna.sessions
                        assert read_range(old)==read_range(transport['uri'])==404
                reset()
                direct=call('load',device=device['id'],key='master').json
                def ignored(peer,cmd,**kwargs):
                    if cmd=='GetPositionInfo':return {'RelTime':'00:00:01'}
                    if cmd=='Seek':return {}
                    return original_soap(peer,cmd,**kwargs)
                with patch.object(dlna,'soap',side_effect=ignored):
                    assert call('seek',session=direct['session'],time=6).json==dict(mode='segment',time=6)
                    assert media().data==b'fLaC'
                assert learned()=={'seek.flac'}
                reset()
                assert not learned()
                faults.append('714')
                assert call('load',device=device['id'],key='master').json['output'].startswith('MP3')
                manual=call('load',device=device['id'],key='demo',profile='mp3',selection='manual').json
                assert manual['source']=='OPUS',manual
            with patch.object(dlna,'sink_types',return_value={'audio/flac','audio/mpeg'}):
                assert call('load',device=device['id'],key='master',mp3Key='direct').json['output']=='FLAC direct'
            files['master']['recording']='other'
            assert dlna_audio.source('demo')=='demo'
            load()
            (m.LIBRARY/'demo.opus').write_bytes(b'changed')
            assert media().status_code==409
        httpd.shutdown()


with tempfile.TemporaryDirectory() as work, patch.dict(os.environ,DLNA_BASE_URL=''):
    m.STATE=m.LIBRARY=m.ARCHIVE=Path(work)
    path=m.LIBRARY/'demo.opus'
    m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=10',path])
    server.lib.data={'files':{'demo':dict(codec='Opus',id='demo',root='library',rel=path.name,stamp=catalog.stamp(path))}}
    test()
    print('DLNA SSDP, SOAP, transport, Range, expiration and receiver isolation OK')
