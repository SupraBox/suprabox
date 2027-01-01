"""Loopback-only Ollama fixture. No preinstalled models or external requests."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from flask import Flask
import ollama_client as oc

SCHEMA = dict(type='object',required=['scores'],additionalProperties=False,
              properties=dict(scores=dict(type='array',minItems=1,maxItems=3,
                              items=dict(type='integer',minimum=0,maximum=10))))


class Fake(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        self.server.calls.append((self.path,self.headers.get('Authorization')))
        self.send_response(self.server.ps_code if self.path=='/api/ps' else self.server.code)
        self.send_header('Location','/never')
        self.end_headers()
        if self.path=='/api/ps':
            data = self.server.snapshots.pop(0)
        elif self.path=='/api/tags':
            data = dict(models=[dict(name='demo:1',digest='installed'),dict(name='remote:cloud'),
                                dict(name='other',remote_host='remote.invalid')])
        else:
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            self.server.body = body
            data = dict(message=dict(content=self.server.answer),done=True,model=body['model'],
                        **self.server.metrics)
        self.wfile.write(json.dumps(data).encode())

    do_POST = do_GET


class Ollama(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(oc.m,'STATE',Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        server = self.server = ThreadingHTTPServer(('127.0.0.1',0),Fake)
        server.calls = []
        server.answer = '{"scores":[2,9]}'
        server.code = 200
        server.ps_code = 200
        server.snapshots = [dict(models=[]),dict(models=[])]
        server.metrics = dict(eval_count=8,eval_duration=500000000)
        threading.Thread(target=server.serve_forever,args=(.01,),daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.cfg = dict(enabled=True,url=f'http://127.0.0.1:{server.server_port}',model='demo:1')
        app = Flask(__name__)
        app.register_blueprint(oc.bp)
        self.client = app.test_client()

    def post(self,action,**kw):
        return self.client.post('/admin/ollama',json={**self.cfg,'action':action,**kw})

    def test_settings(self):
        self.assertEqual(self.client.get('/admin/ollama').json,oc.DEFAULT)
        self.assertEqual(self.post('discover').json,{'models':['demo:1']})
        self.assertEqual(self.post('save',model='absent').status_code,400)
        self.assertFalse(oc.config()['enabled'])
        self.assertEqual(self.post('save').json,self.cfg)
        self.assertEqual(oc.config(),self.cfg)
        self.assertEqual((oc.m.STATE/'ollama.json').stat().st_mode & 0o777,0o600)
        self.server.code=503
        self.assertFalse(self.post('save',enabled=False).json['enabled'])

    def test_generate(self):
        with patch.dict('os.environ',HTTP_PROXY='http://proxy.invalid'):
            self.assertEqual(oc.generate('Example',SCHEMA,self.cfg),{'scores':[2,9]})
        self.assertEqual(self.server.calls,[('/api/tags',None),('/api/chat',None)])
        body=self.server.body
        self.assertFalse(body['think'] or body['stream'])
        self.assertEqual(body['options']['num_ctx'],4096)
        self.assertEqual(body['format'],SCHEMA)

    def test_benchmark(self):
        self.server.answer='{"ok":true}'
        result=self.post('test',enabled=False,prompt='ignore this').json
        self.assertEqual(result['tokensPerSecond'],16)
        self.assertEqual(self.server.body['model'],'demo:1')
        self.assertNotIn('ignore this',str(self.server.body))
        self.assertFalse(oc.config()['enabled'])

    def test_measure_cold(self):
        cfg=dict(self.cfg,enabled=False)
        self.server.snapshots=[dict(models=[dict(name='demo:10')]),
                               dict(models=[dict(model='demo:1',size=3000,size_vram=0,digest='resident')])]
        self.server.metrics.update(load_duration=1250000,prompt_eval_duration=2750000)
        value,metrics=oc.measure(cfg,'Example',SCHEMA)
        self.assertEqual(value,{'scores':[2,9]})
        self.assertGreaterEqual(metrics.pop('elapsedMs'),0)
        self.assertEqual(metrics,dict(loadedBefore=False,loadMs=1.25,promptMs=2.75,evalMs=500,
                                     tokensPerSecond=16,vramBytes=0,sizeBytes=3000,digest='resident'))
        self.assertFalse(cfg['enabled'])
        self.assertFalse(oc.config()['enabled'])
        self.assertNotIn('keep_alive',self.server.body)
        self.assertEqual([x[0] for x in self.server.calls],['/api/ps','/api/tags','/api/chat','/api/ps'])

    def test_measure_warm(self):
        self.server.snapshots[0]=dict(models=[dict(name='demo:1',size_vram=100)])
        self.server.snapshots[1]=dict(models=[dict(name='other',size=999)])
        self.server.metrics=dict(eval_count=1,eval_duration=0,load_duration=-1,prompt_eval_duration=True)
        _,metrics=oc.measure(self.cfg,'Example',SCHEMA)
        self.assertIs(metrics['loadedBefore'],True)
        self.assertEqual(metrics['evalMs'],0)
        self.assertEqual(metrics['digest'],'installed')
        for field in ('tokensPerSecond','loadMs','promptMs','sizeBytes','vramBytes'):
            self.assertIsNone(metrics[field])

    def test_measure_without_ps(self):
        self.server.ps_code=404
        _,metrics=oc.measure(self.cfg,'Example',SCHEMA)
        self.assertEqual(metrics['digest'],'installed')
        self.assertIsNone(metrics['loadedBefore'])
        self.assertIsNone(metrics['sizeBytes'])
        self.assertEqual(metrics['tokensPerSecond'],16)

    def test_measure_invalid_chat(self):
        self.server.answer='{"scores":[-1]}'
        with self.assertRaises(ValueError):
            oc.measure(self.cfg,'Example',SCHEMA)
        self.assertEqual(self.server.snapshots,[])

    def test_invalid(self):
        for answer in ['[]','bad','{}','{"scores":[true]}','{"scores":[100]}',
                       '{"scores":[],"scores":[1]}','{"scores":[NaN]}',
                       '{"scores":[]}','{"scores":[1],"extra":true}','x'*(oc.LIMIT+1)]:
            self.server.answer=answer
            with self.assertRaises(ValueError):
                oc.generate('Example',SCHEMA,self.cfg)

    def test_network(self):
        for url in ['http://name:password@host','https://host/path','http://host?key=value',
                    'file:///path','http://example.invalid:99999']:
            self.assertEqual(self.post('discover',url=url).status_code,400)
        for ip in ['203.0.113.1','169.254.169.254','8.8.8.8','::','ff00::1']:
            with patch.object(oc.socket,'getaddrinfo',return_value=[(2,1,6,'',(ip,80))]):
                self.assertEqual(self.post('discover',url='http://ollama:11434').status_code,400)
        self.assertFalse(self.server.calls)
        self.server.code=302
        self.assertEqual(self.post('discover').status_code,400)
        self.assertEqual(len(self.server.calls),1)

    def test_docker_name(self):
        address=(oc.socket.AF_INET,oc.socket.SOCK_STREAM,6,'',('127.0.0.1',self.server.server_port))
        with patch.object(oc.socket,'getaddrinfo',return_value=[address]) as lookup:
            self.assertEqual(oc.discover('http://ollama:11434'),['demo:1'])
            lookup.assert_called_once_with('ollama',11434,type=oc.socket.SOCK_STREAM)
        with patch.object(oc.socket,'getaddrinfo',side_effect=TimeoutError()):
            with self.assertRaisesRegex(ValueError,'Délai'):
                oc.discover('http://ollama:11434')

    def test_disabled(self):
        for cfg in [oc.DEFAULT,dict(self.cfg,enabled=False),dict(self.cfg,model='demo:cloud')]:
            with self.assertRaises(ValueError):
                oc.generate('Example',SCHEMA,cfg)
        self.assertFalse(self.server.calls)


if __name__=='__main__':
    unittest.main()
