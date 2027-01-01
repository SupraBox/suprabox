"""Offline module switches: synthetic media, local sockets and no renderer."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import socket
import tempfile
import sys
import time
import unittest
from unittest.mock import patch

from flask import Flask
import catalog
import dlna
import dlna_audio
import module_policy
import ollama_client as client
import ollama_compare as compare


class ModuleSwitches(unittest.TestCase):
    def setUp(self):
        self.flags = {'dlna': True, 'ollama': True}
        policy = patch.object(module_policy, 'enabled', side_effect=self.flags.get)
        policy.start()
        self.addCleanup(policy.stop)
        self.addCleanup(dlna.module_disabled)
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(client.bp)
        self.app.register_blueprint(compare.bp)
        self.http = self.app.test_client()

    def test_no_network_or_conversion_when_disabled(self):
        self.flags.update(dlna=False, ollama=False)
        dlna.register(self.app, None, lambda: 'admin')
        with patch.object(socket,'socket') as sock, patch.object(socket,'getaddrinfo') as dns, \
                patch.object(dlna_audio.subprocess,'Popen') as convert:
            for endpoint in ('/listen/dlna','/admin/ollama','/admin/ollama/compare'):
                self.assertEqual(self.http.post(endpoint,json={'action':'discover'}).status_code,403)
            self.assertEqual(self.http.get('/listen/cast/ticket').status_code,404)
            self.assertFalse(client.config()['enabled'])
            with self.assertRaises(ValueError):
                client.discover('http://localhost:11434')
            with self.assertRaises(dlna.Error):
                dlna.search()
            with self.assertRaises(dlna.Error):
                dlna.xml('http://192.168.1.1/')
            with self.assertRaises(dlna_audio.ConversionError):
                dlna_audio._convert(['ffmpeg'], timeout=1, stderr=None)
            sock.assert_not_called()
            dns.assert_not_called()
            convert.assert_not_called()

    def test_revoke_open_stream(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/'demo.mp3'
            path.write_bytes(b'a'*100000)
            dlna.register(self.app, lambda key:(path,'audio/mpeg'), lambda:'admin')
            device = {'ip':'127.0.0.1','until':time.monotonic()+60}
            dlna.devices['one'] = device
            dlna.sessions['one'] = dict(ticket='token',key='test',device=device,stamp=catalog.stamp(path),
                                        resource=path,mime='audio/mpeg',until=device['until'])
            with self.http.get('/listen/cast/token', buffered=False) as response:
                stream = iter(response.response)
                self.assertTrue(next(stream))
                self.flags['dlna'] = False
                dlna.module_disabled()
                self.assertEqual(list(stream),[])
            self.assertFalse(dlna.devices or dlna.sessions)
            self.flags['dlna'] = True
            self.assertEqual(self.http.get('/listen/cast/token').status_code,404)

    def test_stop_conversion(self):
        with ThreadPoolExecutor(1) as pool:
            worker = pool.submit(dlna_audio._convert,
                                 [sys.executable,'-c','import time; time.sleep(8)'],
                                 timeout=10,stderr=None)
            for _ in range(100):
                with dlna_audio._guard:
                    if dlna_audio._processes:
                        break
                time.sleep(.01)
            self.flags['dlna'] = False
            dlna.module_disabled()
            with self.assertRaises(dlna_audio.ConversionError):
                worker.result(timeout=2)
            self.assertFalse(dlna_audio._processes)

    def test_stop_comparison_during_http(self):
        # Hold a real loopback response open. The callback must release the
        # waiting worker before the normal Ollama timeout, without another case.
        with tempfile.TemporaryDirectory() as tmp, patch.object(compare.pipeline,'STATE',Path(tmp)), \
                socket.socket() as listener, ThreadPoolExecutor(1) as pool:
            listener.bind(('127.0.0.1',0))
            listener.listen()
            listener.settimeout(3)
            url = 'http://127.0.0.1:'+str(listener.getsockname()[1])
            run = dict(id='test',models=['demo'],results=[],status='running')
            compare._active = run
            compare._stop.clear()
            worker = pool.submit(compare._work,run,dict(url=url))
            with listener.accept()[0] as peer:
                peer.settimeout(3)
                self.assertIn(b'GET /api/ps',peer.recv(4096))
                self.flags['ollama'] = False
                compare.module_disabled()
                worker.result(timeout=3)
                self.assertEqual(peer.recv(1),b'')
            self.assertEqual(run['status'],'stopped')
            self.assertEqual(run['results'],[])
            self.assertFalse(client._sockets)
            self.assertIsNone(compare._active)


if __name__ == '__main__':
    unittest.main()
