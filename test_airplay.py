"""Loopback only, synthetic silence with an RTSP control and RTP packet sink."""
import socket
import socketserver
import threading
import time
import unittest
from unittest.mock import patch
from pathlib import Path
import tempfile
import re
import bridge_airplay as air
from test_local_bridge import Source
from relay_linux import TICKET


class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        while line:=self.rfile.readline():
            method=line.split()[0].decode()
            self.server.methods.append(method)
            headers={}
            while (line:=self.rfile.readline().strip()):
                k,v=line.decode().split(':',1)
                headers[k.lower()]=v.strip()
            payload=self.rfile.read(int(headers.get('content-length','0')))
            if payload.startswith(b'volume:'):
                self.server.levels.append(float(payload.split(b':')[1]))
            fields='Session: 42\r\n'
            if method=='SETUP':
                a,b,c=self.server.ports
                fields+=f'Transport: RTP/AVP/UDP;unicast;mode=record;server_port={a};control_port={b};timing_port={c}\r\n'
            self.wfile.write(f"RTSP/1.0 200 OK\r\nCSeq: {headers['cseq']}\r\n{fields}Audio-Latency: 11025\r\n\r\n".encode())


class AirPlay(unittest.TestCase):
    def test_pinned(self):
        cfg=dict(id='ABCDEF123456',ip='192.168.1.40',port=1024)
        line=r'=;eth0;IPv4;ABCDEF123456\064AVR;_raop._tcp;local;avr.local;192.168.1.40;1024;"tp=UDP" "cn=0,1" "pw=false" "et=0,4"'
        self.assertEqual(air.resolve(line,cfg)[1]['name'],'AirPlay · AVR')
        moved=line.replace(';1024;', ';1027;')
        auto=dict(cfg,port='auto')
        self.assertIsNone(air.resolve(moved,cfg))
        self.assertEqual(air.resolve(moved,auto)[1]['port'],1027)
        self.assertEqual(air.resolve(line,auto)[0],air.resolve(moved,auto)[0])
        self.assertIsNone(air.resolve(line+'\n'+moved,auto))
        for bad in ('22','65536','-1027','7000x'):
            self.assertIsNone(air.resolve(moved.replace(';1027;',';'+bad+';'),auto))
        for src in ('ABCDEF','192.168.1.40','_raop._tcp','UDP','false'):
            self.assertIsNone(air.resolve(moved.replace(src,'bad'),auto))
        for bad in ('UDP','false','ABCDEF','1024','192.168.1.40','0,4'):
            self.assertIsNone(air.resolve(line.replace(bad,'bad'),cfg))

    def test_loopback(self):
        root=Path.home()/'sb-raop-test/root'
        if not (root/'usr/bin/pulseaudio').is_file():
            self.skipTest('Private ARM runtime required')
        with patch.object(air,'ROOT',root),socketserver.ThreadingTCPServer(('127.0.0.1',0),Handler) as server:
            server.daemon_threads=True
            server.methods,server.levels,server.ports=[],[],[]
            udp=[]
            for _ in range(3):
                s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
                self.addCleanup(s.close)
                s.bind(('127.0.0.1',0))
                udp.append(s)
                server.ports.append(s.getsockname()[1])
            threading.Thread(target=server.serve_forever,daemon=True).start()
            sender=air.Sender(*server.server_address)
            try:
                src=Source(15)
                src.origin='http://127.0.0.1:8791'
                src.auth='fixture'
                local=sender.local
                local.load(src,src.origin+'/listen/cast/'+'a'*43+'.wav',TICKET)
                local.execute(src,'Play',{},TICKET)
                udp[0].settimeout(6)
                for _ in range(5):
                    self.assertGreater(len(udp[0].recv(4096)),100)
                self.assertIn('RECORD',server.methods)
                self.assertTrue(server.levels and max(server.levels)<-10)
                self.assertEqual(sender.volume(0),dict(level='30',via='AirPlay'))
                for step in (1,-1):
                    n=len(server.levels)
                    sender.volume(step)
                    for _ in range(60):
                        if len(server.levels)>n:
                            break
                        time.sleep(.025)
                    self.assertGreater(len(server.levels),n)
                    self.assertGreater(step*(server.levels[-1]-server.levels[n-1]),0)
                local.execute(src,'Pause',{},TICKET)
                local.execute(src,'Play',{},TICKET)
                local.execute(src,'Stop',{},TICKET)
            finally:
                print(server.methods,server.levels)
                sender.close()
                server.shutdown()

class BridgeTests(unittest.TestCase):
    def test_fallback(self):
        from unittest.mock import Mock
        sender=air.Sender.__new__(air.Sender)
        sender.levels={}
        sender.local=Mock()
        engine=sender.local.engine
        sender.fallback=False
        sender._pactl=Mock(side_effect=FileNotFoundError)
        engine.volume.side_effect=[65,60]
        self.assertEqual(sender.volume(-1),dict(level='60',via='mpv'))
        engine.volume.assert_called_with(60)
        sender.fallback=False
        engine.reset_mock()
        sender._pactl.side_effect=['Volume: left: 19660 / 30%, right: 19660 / 30%',TimeoutError()]
        with self.assertRaises(ValueError):
            sender.volume(1)
        engine.volume.assert_not_called()
        self.assertTrue(sender.fallback)
        with self.assertRaises(ValueError):
            sender.volume(4)

    def test_batch(self):
        import bridge_volume as volume
        from unittest.mock import Mock
        engine=Mock()
        engine.volume.side_effect=[50,55,60,65]
        self.assertEqual(volume.level(engine,3,False),dict(level='65',via='mpv'))
        engine.reset_mock()
        with patch.object(volume,'_status',side_effect=[25,27]),patch.object(volume,'_ctl',return_value='OK') as ctl:
            self.assertEqual(volume.level(engine,2,True),dict(level='27',via='CEC'))
            self.assertEqual(ctl.call_count,4)
        with patch.object(volume,'_status',side_effect=[25,None]),patch.object(volume,'_ctl',return_value='OK'):
            with self.assertRaises(ValueError):
                volume.level(engine,1,True)
        engine.volume.assert_not_called()

    def test_airbridge_progress(self):
        from unittest.mock import Mock
        import upnp
        local=air.Local.__new__(air.Local)
        local.engine=Mock()
        local.kind='airplay'
        local.file=local.pending=None
        local.gateway=Mock()
        relay=Mock(origin='http://127.0.0.1:8791')
        uri=relay.origin+'/listen/cast/'+'a'*43+'.flac'
        local.execute(relay,'SetAVTransportURI',dict(CurrentURI=uri,
                      CurrentURIMetaData=upnp.metadata(uri,'audio/flac','Test',164.5,1200,False)),TICKET)
        for state,ms in [('playing',12400),('paused',12400),('playing',5500),('playing',165000)]:
            local.engine.state.return_value=dict(state=state,positionMs=ms,durationMs=None,index=0)
            r=local.execute(relay,'GetPositionInfo',{},TICKET)
            self.assertEqual(r['TrackDuration'],'00:02:44')
            self.assertEqual(r['RelTime'],r['AbsTime'])
            self.assertEqual(int(r['PositionMs']),min(164500,ms))
        local.execute(relay,'SetAVTransportURI',dict(CurrentURI=uri),TICKET)
        self.assertEqual(local.execute(relay,'GetPositionInfo',{},TICKET)['DurationMs'],'0')

    def test_resume(self):
        from unittest.mock import Mock
        player=air.Local.__new__(air.Local)
        player.kind='hdmi'
        player.file='first'
        player.started=True
        player.pending=('second','uri')
        player.engine=Mock()
        player.checkpoint=None
        player.recovered=False
        player.engine.state.return_value=dict(state='playing',index=0,positionMs=9100,durationMs=50000)
        player._state()
        player.engine.state.return_value=dict(state='error')
        self.assertEqual(player._state()['state'],'loading')
        player.engine.play.assert_called_once_with(['first'],resume_ms=9100)
        player.engine.set_next.assert_called_once_with('first','second')
        self.assertEqual(player._state()['state'],'error')
        player.engine.play.assert_called_once()
        player.recovered=False
        player.engine.state.return_value=dict(state='ended')
        self.assertEqual(player._state()['state'],'ended')
        player.engine.play.assert_called_once()
