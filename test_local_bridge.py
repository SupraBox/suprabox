"""Loopback HTTP, no external network, synthetic audio, null mpv output."""
import hashlib
import json
import http.client
import io
from pathlib import Path
import tempfile
import re
import shutil
import subprocess
import threading
import time
import unittest
import wave
from unittest.mock import Mock

from relay_linux import Relay
from bridge_audio import Local


class Source:
    def __init__(self,length=5):
        self.requests=[]
        self.length=length
        self.redirect=False
        self.gate=threading.Event()
        self.gate.set()
        self.closed=threading.Event()

    def connect(self):
        conn=Mock()
        conn.getresponse.side_effect=lambda:self.response(*conn.request.call_args.args,
                                                          **conn.request.call_args.kwargs)
        conn.close.side_effect=self.closed.set
        return conn

    def response(self,method,path,headers):
        self.requests.append((method,path,headers))
        stream=io.BytesIO()
        with wave.open(stream,'wb') as f:
            f.setparams((2,2,48000,self.length*48000,'NONE',''))
            f.writeframesraw(b'')
        head=bytearray(stream.getvalue())
        size=self.length*48000*4+44
        head[4:8]=(size-8).to_bytes(4,'little')
        head[40:44]=(size-44).to_bytes(4,'little')
        start=0
        end=size-1
        status=200
        fields={}
        if 'Range' in headers:
            start,last=re.fullmatch(r'bytes=(\d+)-(\d*)',headers['Range']).groups()
            start=int(start)
            end=min(end,int(last)) if last else end
            status=206
            fields['Content-Range']=f'bytes {start}-{end}/{size}'
        fields['Content-Length']=str(end-start+1)
        def read(n):
            nonlocal start
            if start>1024*1024:
                self.gate.wait(5)
            n=min(n,max(0,end+1-start))
            data=bytes(head[start:start+n]).ljust(n,b'\0')
            start+=n
            return data
        return Mock(status=302 if self.redirect else status,getheader=fields.get,read=read)


@unittest.skipUnless(shutil.which('mpv'),'mpv requis')
class Playback(unittest.TestCase):
    def setUp(self):
        self.local=Local('',0,'null')
        self.addCleanup(self.local.close)
        self.relay=Relay('https://example.invalid','a'*32+'.'+'b'*64,'192.168.10.2',8791,[],self.local)
        self.key=self.relay.execute(dict(action='discover'))[0]['id']
        self.src=Source()
        self.relay.connect=self.src.connect
        self.uri=self.relay.origin+'/listen/cast/'+'a'*43+'.wav'

    def command(self,action,**args):
        return self.relay.execute(dict(action=action,device=self.key,args=args))

    def wait(self,test):
        for _ in range(120):
            state=self.local.engine.state()
            if test(state):
                return
            time.sleep(.025)
        self.fail(str(state))

    def get(self,name,method='GET',**headers):
        conn=http.client.HTTPConnection('127.0.0.1',self.local.gateway.server_port,timeout=2)
        try:
            conn.request(method,'/'+name,headers=headers)
            r=conn.getresponse()
            return r.status,r.read()
        finally:
            conn.close()

    def test_hdmi_sound(self):
        self.assertTrue(self.relay.execute(dict(action='discover'))[0]['rendering'])
        def sound(action, **args):
            return self.command(action, Channel='Master', **args)
        level = int(sound('GetVolume')['CurrentVolume'])
        self.assertTrue(1 <= level <= 100)
        self.assertEqual(sound('GetMute')['CurrentMute'], '0')
        sound('SetVolume', DesiredVolume=str(level-1))
        sound('SetMute', DesiredMute='1')
        self.assertEqual(sound('GetMute')['CurrentMute'], '1')
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.command('Play')
        self.wait(lambda s:s['state']=='playing')
        self.assertEqual(sound('GetMute')['CurrentMute'], '1')
        sound('SetMute', DesiredMute='0')
        self.assertEqual(sound('GetMute')['CurrentMute'], '0')
        self.assertEqual(sound('GetVolume')['CurrentVolume'], str(level-1))
        self.command('Stop')
        sound('SetVolume', DesiredVolume=str(level))
        self.assertEqual(sound('GetVolume')['CurrentVolume'], str(level))
        sound('SetVolume', DesiredVolume=str(level-5))
        self.assertEqual(sound('GetVolume')['CurrentVolume'], str(level-5))
        sound('SetVolume', DesiredVolume=str(level))
        for bad in (str(level-6), -1, True, '101', '-1', '0', '50.0', 'mute'):
            with self.assertRaises(ValueError):
                sound('SetVolume', DesiredVolume=bad)
        with self.assertRaises(ValueError):
            sound('SetMute', DesiredMute=True)
        with self.assertRaises(ValueError):
            self.command('SetMute', Channel='Other', DesiredMute='1')
        self.assertEqual(sound('GetVolume')['CurrentVolume'], str(level))

    def test_gateway(self):
        with self.assertRaises(ValueError):
            self.command('SetAVTransportURI',CurrentURI='http://elsewhere/file.wav')
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.assertFalse(self.src.requests)
        name=self.local.file
        self.assertEqual(self.get('unknown.wav')[0],404)
        self.assertEqual(self.get(name,Host='example.invalid')[0],403)
        self.assertEqual(self.get(name,Range='bytes=1-2,4-6')[0],416)
        self.assertFalse(self.src.requests)
        self.assertEqual(self.get(name,method='HEAD'),(200,b''))
        self.assertEqual(self.get(name,Range='bytes=0-3',Cookie='x',Authorization='y'),(206,b'RIFF'))
        self.assertEqual(self.src.requests[-1][2],{'Authorization':self.relay.auth,'Range':'bytes=0-3'})
        self.src.redirect=True
        self.assertEqual(self.get(name)[0],502)
        self.command('Stop')
        self.assertEqual(self.get(name)[0],404)

    def test_resume_after_short_read(self):
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        response=self.src.response
        def interrupted(method,path,headers):
            r=response(method,path,headers)
            if len(self.src.requests)==1:
                data=r.read(29)
                r.read=Mock(side_effect=[data,b''])
            return r
        self.src.response=interrupted
        status,data=self.get(self.local.file,Range='bytes=8-99')
        self.assertEqual(status,206)
        self.assertEqual(self.src.requests[1][2]['Range'],'bytes=37-99')
        self.assertEqual(data,response('GET','',{'Range':'bytes=8-99'}).read(92))

    def test_invalid_span(self):
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        response=self.src.response
        self.src.response=lambda method,path,headers:response(method,path,{'Range':'bytes=1-9'})
        self.assertEqual(self.get(self.local.file,Range='bytes=2-10')[0],502)

    def test_start_position(self):
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        with self.assertRaises(ValueError):
            self.command('Play',ResumeMs=-1)
        self.assertEqual(self.command('Play',ResumeMs=3000),dict(StartedMs='3000'))
        self.wait(lambda s:s['state']=='playing' and 2900<=s['positionMs']<3900)

    def test_immediate_seek(self):
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.command('Play')
        self.command('Seek',Unit='REL_TIME',Target='00:00:03')
        self.wait(lambda s:s['state']=='playing' and 2900<=s['positionMs']<3900)
        with self.assertRaises(ValueError):
            self.command('Seek',Unit='REL_TIME',Target='00:00:61')

    def test_progressive(self):
        # 184 MB, deliberately blocked after 1 MiB. Playback must start anyway.
        self.src.length=960
        self.src.gate.clear()
        self.addCleanup(self.src.gate.set)
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.command('Play')
        self.wait(lambda s:s['state']=='playing' and s['positionMs']>50)
        self.assertFalse(list(self.local.root.iterdir()))
        self.command('Pause')
        self.src.gate.set()
        self.command('Seek',Unit='REL_TIME',Target='00:14:00')
        self.command('Play')
        self.wait(lambda s:s['positionMs']>=839900)
        self.assertTrue(any(int(h['Range'][6:].split('-')[0])>128*1024**2
                            for _,_,h in self.src.requests if 'Range' in h))
        self.command('Stop')
        self.assertFalse(self.local.gateway.routes)

    @unittest.skipUnless(shutil.which('ffmpeg'),'ffmpeg requis')
    def test_flac(self):
        with tempfile.TemporaryDirectory() as tmp:
            src=Path(tmp)/'fixture.flac'
            subprocess.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
                            'sine=duration=5:sample_rate=192000','-sample_fmt','s32',str(src)],check=True)
            data=src.read_bytes()
        def response(method,path,headers):
            start,last=map(str,headers.get('Range','bytes=0-')[6:].split('-'))
            start=int(start)
            end=min(len(data)-1,int(last)) if last else len(data)-1
            r=io.BytesIO(data[start:end+1])
            r.status=206 if 'Range' in headers else 200
            r.getheader={'Content-Length':str(end-start+1),
                'Content-Range':f'bytes {start}-{end}/{len(data)}'}.get
            return r
        self.src.response=response
        self.command('SetAVTransportURI',CurrentURI=self.uri[:-4]+'.flac')
        self.command('Play')
        self.wait(lambda s:s['state']=='playing' and s['positionMs']>70)
        self.command('Pause')
        self.command('Seek',Unit='REL_TIME',Target='00:00:03')
        self.command('Play')
        self.wait(lambda s:s['positionMs']>=2900)
        self.command('Stop')

    def test_revoke_active(self):
        self.src.length=960
        self.src.gate.clear()
        self.addCleanup(self.src.gate.set)
        conn=self.src.connect()
        self.relay.connect=lambda:conn
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.command('Play')
        self.wait(lambda s:s['state']=='playing')
        self.command('Stop')
        conn.sock.shutdown.assert_called()
        self.assertFalse(self.local.gateway.routes)

    def test_next(self):
        self.src.length=2
        self.command('SetAVTransportURI',CurrentURI=self.uri)
        self.command('Play')
        self.wait(lambda s:s['state']=='playing')
        next_uri=self.uri.replace('a'*43,'b'*43)
        with self.assertRaises(ValueError):
            self.command('SetNextAVTransportURI',NextURI=next_uri)
        self.command('SetNextAVTransportURI',NextURI=next_uri,Preload='1')
        self.command('SetNextAVTransportURI',NextURI='',Preload='1')
        self.assertEqual(len(self.local.gateway.routes),1)
        self.command('SetNextAVTransportURI',NextURI=next_uri,Preload='1')
        self.wait(lambda s:s['index']==1 and s['state']=='playing')
        # No controller status query yet. Report the new track without changing the queue.
        conn = Mock()
        conn.getresponse.return_value.status = 204
        connect = self.relay.connect
        self.relay.connect = lambda:conn
        self.relay.poll({})
        self.relay.connect = connect
        payload = conn.request.call_args.args[2]
        self.assertNotIn(next_uri,payload)
        self.assertEqual(json.loads(payload)['projection']['stream'],hashlib.sha256(next_uri.encode()).hexdigest())
        self.assertEqual(self.local.uri,self.uri)
        self.assertEqual(self.command('GetPositionInfo')['TrackURI'],next_uri)
        self.assertEqual(len(self.local.gateway.routes),1)
        third=self.uri.replace('a'*43,'c'*43)
        self.command('SetNextAVTransportURI',NextURI=third,Preload='1')
        self.assertEqual(self.command('GetPositionInfo')['TrackURI'],next_uri)
        self.wait(lambda s:s['index']==1 and s['state']=='playing')
        self.assertEqual(self.command('GetPositionInfo')['TrackURI'],third)
        self.command('Stop')


if __name__=='__main__':
    unittest.main()
