"""Loopback HTTPS Core, outbound relay, real media proxy and simulated renderer."""
from concurrent.futures import ThreadPoolExecutor
import http.client
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from flask import Flask
from werkzeug.serving import make_server, make_ssl_devcert, WSGIRequestHandler

from xml.etree import ElementTree as ET
from PIL import Image
import catalog
import library_ui
import dlna
import pipeline
import relay_core as core
import relay_linux as linux
import system_updates as updates
import upnp


class Quiet(WSGIRequestHandler):
    def log(self, *args):
        pass


class TestRelay(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for ctx in (patch.object(pipeline, 'STATE', root),
                    patch.dict(os.environ, SUPRABOX_DLNA_MODE='relay', DLNA_BASE_URL=''),
                    patch('module_policy.enabled', return_value=True),
                    patch.object(core, '_peer', None)):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.path = root / 'sample.flac'
        self.next = root/'other'/'sample.flac'
        self.next.parent.mkdir()
        files={}
        for key,path,color in [('file',self.path,'red'),('next',self.next,'green')]:
            pipeline.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=1',path])
            Image.new('RGB',(80,80),color).save(path.parent/'cover.jpg')
            files[key]=dict(root='archive',rel=str(path.relative_to(root)),stamp=catalog.stamp(path))
        for ctx in (patch.object(pipeline,'ARCHIVE',root),patch.object(library_ui,'data',{'files':files})):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.resolve=lambda key:(catalog.checked(files[key]),'audio/flac')
        self.app = Flask(__name__)
        dlna.register(self.app, self.resolve, lambda: 'demo')
        self.uid, self.token = updates.register_agent('Linux', '1.4.4-alpha.3', ['dlna-relay'])
        self.addCleanup(core.disconnect, self.uid)
        self.secret = self.uid + '.' + self.token
        self.ip = '192.168.10.8'
        self.bind = '192.168.10.2'

    def test_member_takeover(self):
        app=Flask(__name__)
        dlna.register(app,lambda key:self.resolve('file'),lambda:'admin',require_member=lambda:user)
        client=app.test_client()
        def send(action,**kw):
            return client.post('/listen/outputs',json=dict(action=action,**kw))
        user='alice'
        self.assertEqual(send('forget').status_code,403)
        self.assertEqual(send('discover',url='http://localhost').status_code,403)
        for kind in ('hdmi','airplay','dlna'):
            dev=dict(control=kind,name='Speaker',ip=self.bind)
            if kind!='dlna':
                dev.update(relay=self.uid,receiver=('0' if kind=='hdmi' else '1')*32,
                           origin='http://192.168.10.2:8791',airplay=kind=='airplay')
            with patch.object(dlna,'_discover',return_value=([dev],[],None)), patch.object(
                    dlna,'soap',return_value={'StartedMs':'400'}), patch.object(
                    dlna,'base',return_value='http://192.168.10.2'):
                user='alice'
                a=send('discover').json['devices'][0]
                self.assertFalse(a['ip'])
                args=dict(key='a'*32,profile='native',resumeMs=400)
                first=send('load',device=a['id'],takeover='1',**args)
                self.assertEqual(first.status_code,200,first.data)
                session=first.json['session']
                user='bob'
                b=send('discover').json['devices'][0]['id']
                self.assertEqual(send('stop',session=session).status_code,404)
                self.assertEqual(send('volume',device=b).status_code,409)
                self.assertEqual(send('load',device=b,**args).status_code,409)
                self.assertEqual(send('load',device=b,takeover='1',**args).status_code,200)
                user='alice'
                self.assertEqual(send('status',session=session).status_code,410)
                for who in ('alice','bob'):
                    dlna.revoke_account(who)

    def test_lost_volume_reply_is_not_replayed(self):
        from unittest.mock import Mock, call
        relay=linux.Relay.__new__(linux.Relay)
        relay.local=Mock(file='current')
        reply=dict(id='volume',result=dict(level='28'))
        relay.poll=Mock(side_effect=[TimeoutError(),None])
        self.assertIsNone(relay._poll_once(reply))
        self.assertEqual(relay.poll.call_args_list,[call(reply),call({})])
        relay.local.clear.assert_not_called()
        for error,count in ((upnp.Error(),1),(linux.ssl.SSLError(),1),(ConnectionResetError(),2)):
            relay.poll=Mock(side_effect=error)
            with self.assertRaises(type(error)):
                relay._poll_once(reply)
            self.assertEqual(relay.poll.call_count,count)

    def test_hdmi_status_grace(self):
        from dlna_queue import Player
        q=dict(index=0,keys=['x'],duration=120,seen=True,state='playing')
        player=Player(None)
        with patch.object(player,'_valid',return_value=True),patch.object(
                player,'_call',side_effect=[core.StatusTimeout(),dict(state='PLAYING',time=15),
                                           core.StatusTimeout(),core.StatusTimeout()]) as poll:
            player._tick(q)
            player._tick(q)
            self.assertEqual(q['position'],15)
            player._tick(q)
            with self.assertRaises(core.StatusTimeout):
                player._tick(q)
            self.assertTrue(all(c.args[1]=='status' for c in poll.call_args_list))

    def test_combined_and_legacy_mute(self):
        dev = dict(batchVolume=True,rendering=True)
        for extra, calls in ((dict(CurrentMute='1'),1),({},2)):
            with patch.object(dlna,'soap',side_effect=[dict(level='30',via='CEC',**extra),dict(CurrentMute='1')]) as soap:
                self.assertEqual(dlna.sound(dev,dict(action='sound')),dict(volume=30,volumeVia='CEC',mute=True))
                self.assertEqual(soap.call_count,calls)

    def test_permissions(self):
        client = self.app.test_client()
        def poll(token, scheme='https'):
            return client.post('/api/v1/relay/poll', base_url=scheme+'://localhost',
                               headers={'Authorization': 'Bearer '+token},
                               json={'origin': 'http://192.168.10.2:8791'}).status_code
        other = '.'.join(updates.register_agent('other','1.4.0',['health']))
        self.assertEqual(poll(other), 403)
        self.assertEqual(poll(self.secret, 'http'), 403)
        self.assertEqual(poll(self.secret+'0'), 403)
        self.assertEqual(poll(self.secret), 204)
        with self.assertRaises(ValueError):
            updates.register_agent('second','1.4.1',['dlna-relay'])
        with patch.dict(os.environ, SUPRABOX_DLNA_MODE='direct'):
            self.assertEqual(poll(self.secret),403)
        with patch('module_policy.enabled', return_value=False):
            self.assertEqual(poll(self.secret),403)
        updates.revoke(self.uid)
        self.assertEqual(poll(self.secret),403)
        with patch('dlna.search', side_effect=AssertionError):
            self.assertIn('hors ligne',client.post('/listen/dlna',json={'action':'discover'}).json['error'])

    def test_direct_hdmi(self):
        avr=dict(control='direct',name='AVR',ip=self.ip)
        local=dict(id='0'*32,name='HDMI',ip=self.bind)
        other=dict(id='1'*32,name='AVR',ip=self.ip)
        peer=(self.uid,'http://'+self.bind+':8791',time.monotonic())
        with patch.dict(os.environ,SUPRABOX_DLNA_MODE='direct-hdmi'), patch.object(core,'_peer',peer), \
                patch('dlna.search',side_effect=lambda:[avr]), patch('dlna._remembered',return_value=[]), \
                patch.object(core,'_send',return_value=[local,other]) as send:
            self.assertTrue(core.accepts_bridge())
            self.assertFalse(core.enabled())
            self.assertEqual([x['name'] for x in dlna._discover('admin',None)[0]],['AVR','HDMI'])
            send.side_effect=upnp.Error('Offline')
            self.assertEqual(dlna._discover('admin',None)[0],[avr])
            with patch.object(core,'_peer',None):
                self.assertEqual(dlna._discover('admin',None)[0],[avr])

    def test_explicit_hdmi_start(self):
        device=dict(id='speaker',owner='demo',ip=self.bind,control='test',relay=self.uid,
                    origin='http://'+self.bind+':8791',until=time.monotonic()+60,
                    receiver='0'*32,prepareHDMI=True)
        with updates.database() as db:
            db.execute("INSERT INTO agent_owners VALUES (?,?)",(self.uid,'admin'))
        load=dict(action='load',device='speaker',key='file',profile='native')
        with self.app.test_request_context(),patch.dict(dlna.devices,speaker=device), \
                patch.object(core,'command',return_value={'ready':'0'}) as send:
            core.prepare_hdmi(device)
            send.assert_not_called()
            with updates.database() as db:
                db.execute('CREATE TABLE tv_power(owner TEXT PRIMARY KEY,idle INTEGER,eco INTEGER,cec INTEGER)')
                db.execute("INSERT INTO tv_power VALUES ('admin',2,10,1)")
            with self.assertRaises(core.HDMIUnavailable):
                dlna.control(load,self.resolve,'demo')
            send.assert_called_once_with(device,'PrepareHDMI',dict(tv=True,avr=False))
            send.reset_mock()
            send.return_value={'ready':'1'}
            result=dlna.control(load,self.resolve,'demo')
            try:
                self.assertEqual([x.args[1] for x in send.call_args_list],['PrepareHDMI','SetAVTransportURI','Play'])
            finally:
                dlna.revoke(result['session'])

    def test_cec_cold_start(self):
        import bridge_volume as cec
        from types import SimpleNamespace
        t=[0]
        events=[]
        def run(argv,**kwargs):
            events.append(argv)
            mask = '0000' if t[0]<.5 else '0010'
            return SimpleNamespace(stdout="OSD Name : 'SupraBox'\nLogical Address Mask : 0x"+mask)
        def wait(seconds):
            t[0]+=seconds
        with patch.object(cec.subprocess,'run',side_effect=run), \
                patch.object(cec,'_hdmi_ready',side_effect=lambda:t[0]>=1):
            self.assertTrue(cec.prepare_hdmi(True,True,clock=lambda:t[0],sleep=wait))
            self.assertEqual([e[-1] for e in events if '-t' in e],
                             ['--image-view-on','ui-cmd=power-on-function','--user-control-released'])
            events.clear()
            with patch.object(cec,'_hdmi_ready',return_value=False):
                self.assertFalse(cec.prepare_hdmi(False,True,clock=lambda:t[0],sleep=wait))
            self.assertFalse(any('--image-view-on' in e for e in events))
            self.assertLessEqual(t[0],8)

    def test_resume_before_play(self):
        for kind in ('hdmi','airplay','remote'):
            device=dict(id='speaker',owner='demo',ip=self.bind,control='test',relay=self.uid,
                        origin='http://'+self.bind+':8791',until=time.monotonic()+60,
                        receiver=('0' if kind=='hdmi' else '1')*32,airplay=kind=='airplay')
            with patch.dict(dlna.devices,speaker=device),patch.object(dlna,'soap',return_value={'StartedMs':'400'}) as send:
                result=dlna.control(dict(action='load',device='speaker',key='file',profile='native',
                                         resumeMs=400),self.resolve,'demo')
                try:
                    expected={} if kind=='remote' else dict(ResumeMs=400)
                    send.assert_called_with(device,'Play',Speed=1,**expected)
                    self.assertEqual(result['startedMs'],expected.get('ResumeMs',0))
                finally:
                    dlna.revoke(result['session'])

    def test_cancel_hdmi_preload(self):
        device=dict(relay=self.uid,receiver='0'*32)
        old={'key':'next'}
        session=dict(device=device,attempted='next',upcoming=old)
        with patch.object(dlna,'soap',side_effect=[upnp.Error('lost'),{}]) as send:
            dlna.prepare_next(session,None,self.resolve)
            self.assertTrue(old['revoked'])
            self.assertTrue(session['cancel_pending'])
            dlna.prepare_next(session,None,self.resolve)
            send.assert_called_with(device,'SetNextAVTransportURI',NextURI='',NextURIMetaData='',Preload='1')
            self.assertNotIn('cancel_pending',session)
            dlna.prepare_next(session,None,self.resolve)
            self.assertEqual(send.call_count,2)

    def test_ambiguous_routes(self):
        first=dict(id='a'*32,ip=self.ip,name='Salon')
        peer=(self.uid,'http://'+self.bind+':8791',time.monotonic())
        with patch.object(core,'_peer',peer):
            for other in (dict(first,id='b'*32),dict(first,ip='192.168.10.9'),
                          dict(first,id='c'*32,ip=self.bind)):
                with patch.object(core,'_send',return_value=[first,other]), self.assertRaises(upnp.Error):
                    core.discover()

    def test_boundaries(self):
        with self.assertRaises(ValueError):
            linux.Relay('http://localhost', self.secret,self.bind,8791,[self.ip])
        agent = linux.Relay('https://localhost',self.secret,self.bind,8791,[self.ip])
        with patch('upnp.search',return_value=[dict(ip='192.168.10.9',control='other')]):
            self.assertEqual(agent.execute(dict(action='discover')),[])
        agent.devices['d'] = dict(ip=self.ip,rendering={'control':'fixture'})
        with patch('upnp.soap',return_value={'CurrentVolume':'20'}) as speaker:
            self.assertEqual(agent.execute(dict(action='GetVolume',device='d',args={})),{'CurrentVolume':'20'})
            self.assertEqual(speaker.call_args.kwargs,dict(Channel='Master'))
            with self.assertRaises(ValueError):
                agent.execute(dict(action='SetVolume',device='d',args=dict(DesiredVolume='130')))
        with patch('upnp.soap',side_effect=AssertionError):
            for action in ('POST','SetAVTransportURI'):
                with self.assertRaises(ValueError):
                    agent.execute(dict(action=action,device='d',args=dict(CurrentURI='http://elsewhere/')))
        self.assertFalse(agent.tickets)
        uri=agent.origin+'/listen/cast/'+'a'*43+'.flac'
        foreign='https://outside.invalid/secret'
        raw=upnp.metadata(uri,'audio/flac','A & B',42,123,False).replace(uri+'.jpg',foreign)
        with patch('upnp.soap',return_value={}) as speaker:
            agent.execute(dict(action='SetAVTransportURI',device='d',
                               args=dict(CurrentURI=uri,CurrentURIMetaData=raw)))
            rebuilt=speaker.call_args.kwargs['CurrentURIMetaData']
            self.assertNotIn(foreign,rebuilt)
            self.assertEqual(ET.fromstring(rebuilt).find('.//{*}albumArtURI').text,uri+'.jpg')

    def serve(self, server):
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_stream(self):
        ssl = make_ssl_devcert(str(self.path.parent/'tls'),host='localhost')
        trust = patch.dict(os.environ, SSL_CERT_FILE=ssl[0])
        trust.start()
        self.addCleanup(trust.stop)
        port = self.serve(make_server('127.0.0.1',0,self.app,threaded=True,ssl_context=ssl,
                                      request_handler=Quiet))
        relay = linux.Relay(f'https://localhost:{port}',self.secret,self.bind,8791,[self.ip])
        # Only the loopback fixture may impersonate a local renderer.
        local = linux.LocalServer(('127.0.0.1',0),linux.Media)
        local.relay = relay
        relay.allowed.add('127.0.0.1')
        media_port = self.serve(local)
        device = dict(ip=self.ip,control='fixture',name='Salon',manager={})
        def fetch(path,method='GET'):
            conn = http.client.HTTPConnection('127.0.0.1',media_port,timeout=4)
            try:
                conn.request(method,path,headers={} if path.endswith('.jpg') else {'Range':'bytes=2-5'})
                response = conn.getresponse()
                self.assertEqual(response.getheader('Cache-Control'),'private, no-store')
                return response.status,response.read()
            finally:
                conn.close()
        def drive(fn):
            future = pool.submit(fn)
            deadline = time.monotonic()+8
            while not future.done() and time.monotonic()<deadline:
                job = relay.poll({})
                if job:
                    relay.poll(dict(id=job['id'],result=relay.execute(job)))
                time.sleep(.01)
            return future.result(timeout=1)
        self.assertIsNone(relay.poll({}))
        with ThreadPoolExecutor(1) as pool, patch('upnp.search',return_value=[device]), \
                patch('upnp.soap',return_value={}) as soap, patch('dlna_audio.duration',return_value=60):
            def discover():
                return self.app.test_client().post('/listen/dlna',json={'action':'discover'}).json
            key = drive(discover)['devices'][0]['id']
            d = dlna.devices[key]
            loaded=drive(lambda: dlna.start(d,'file',self.resolve,False))
            self.assertEqual([x.args[1] for x in soap.call_args_list],['SetAVTransportURI','Play'])
            path = relay.tickets['127.0.0.1'] = relay.tickets[self.ip]
            self.assertEqual(self.app.test_client().get(path).status_code,404)
            self.assertEqual(fetch(path+'x')[0],404)
            self.assertEqual(fetch(path,'HEAD'),(206,b''))
            self.assertEqual(fetch(path),(206,self.path.read_bytes()[2:6]))
            artwork=path+'.jpg'
            def check_uri(field,ticket):
                args=soap.call_args_list[-2 if field=='CurrentURI' else -1].kwargs
                raw=args[field+'MetaData']
                self.assertNotIn(self.secret,raw)
                self.assertEqual(ET.fromstring(raw).find('.//{*}albumArtURI').text,relay.origin+ticket+'.jpg')
            check_uri('CurrentURI',path)
            self.assertEqual(self.app.test_client().get(artwork).status_code,404)
            self.assertEqual(fetch(artwork,'HEAD'),(200,b''))
            status,jpeg=fetch(artwork)
            self.assertEqual(status,200)
            self.assertTrue(jpeg.startswith(b'\xff\xd8'))
            self.assertEqual(fetch(artwork+'?x=1')[0],404)
            session=dlna.sessions[loaded['session']]
            drive(lambda: dlna.prepare_next(session,'next',self.resolve))
            upcoming=relay.upcoming[self.ip]
            check_uri('NextURI',upcoming)
            self.assertEqual(fetch(upcoming+'.jpg')[0],404)
            relay.upcoming['127.0.0.1']=upcoming
            status,other=fetch(upcoming+'.jpg')
            self.assertEqual(status,200)
            self.assertNotEqual(other,jpeg)
            self.assertFalse(session['upcoming']['fetched'])
            drive(lambda: dlna.soap(d,'Pause'))
            device['relativeHK']=True
            drive(lambda: dlna.soap(d,'Stop'))
            self.assertEqual(relay.tickets[self.ip],path)
            soap.return_value={'CurrentTransportState':'TRANSITIONING'}
            drive(lambda: dlna.soap(d,'GetTransportInfo'))
            self.assertEqual(relay.tickets[self.ip],path)
            soap.return_value={'CurrentTransportState':'STOPPED'}
            drive(lambda: dlna.soap(d,'GetTransportInfo'))
            self.assertNotIn(self.ip,relay.tickets)
            updates.revoke(self.uid)
            self.assertEqual(fetch(path)[0],404)
            self.assertEqual(fetch(artwork)[0],404)
            self.assertEqual(fetch(upcoming+'.jpg')[0],404)
            self.assertNotIn(key,dlna.devices)


if __name__ == '__main__':
    unittest.main()
