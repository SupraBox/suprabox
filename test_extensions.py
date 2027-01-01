"""Synthetic, network-free extension fixtures."""
import io
import os
from pathlib import Path
import socket
import tempfile
import time
import unittest
from unittest.mock import patch

import server
import extensions as e

URL='http://charts-local:8080'
TOKEN='private-fixture-key'
MANIFEST=dict(api=1,id='demo',name='Demo',version='1.0',capabilities=['charts'])
ALBUM=dict(rank=1,artist='Artist',title='Album')
CHART=dict(id='weekly',provider='Demo',country='FR',week='2026-W51',albums=[ALBUM])


def address(ip):
    return socket.AF_INET,socket.SOCK_STREAM,6,'',(ip,8080)


class Plugins(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for ctx in (patch.object(e.m,'STATE',Path(tmp.name)),
                    patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS=URL,SUPRABOX_KEY_FILE='',SUPRABOX_SANDBOX='0',SUPRABOX_PASSWORD='fixture local password only')):
            ctx.start()
            self.addCleanup(ctx.stop)
        self.password='fixture local password only'
        server.accounts.init(self.password)
        self.client=server.app.test_client()
        self.login(self.client,'admin')

    def login(self,client,user):
        csrf=client.get('/auth/session').json['csrf']
        r=client.post('/auth/login',headers={'X-SupraBox':csrf},json=dict(username=user,password=self.password))
        self.assertEqual(r.status_code,200)

    def send(self,action,**kw):
        csrf=self.client.get('/auth/session').json['csrf']
        response=self.client.post('/admin/extensions',json=dict(action=action,**kw),headers={'X-SupraBox':csrf})
        self.assertNotIn(TOKEN,response.get_data(as_text=True))
        return response

    def test_ack_before_dispatch(self):
        from contextlib import ExitStack
        with ExitStack() as stack:
            guards = [stack.enter_context(patch.object(e,name,side_effect=AssertionError(name)))
                      for name in ('_github','_package','_refresh','_managed_token','_probe','_load','_save')]
            for action in ('install','add','package','rollback','accept','rotate','saveGithub','configure'):
                for ack in ({},{'thirdPartyAcknowledged':False},{'thirdPartyAcknowledged':'true'},
                            {'thirdPartyAcknowledged':1},{'thirdPartyAcknowledged':None}):
                    with self.subTest(action=action,ack=ack):
                        r=self.send(action,enabled=True,origin='official',manifest=dict(MANIFEST,origin='official'),
                                    token=TOKEN,credential=TOKEN,zip=TOKEN,**ack)
                        self.assertEqual(r.status_code,403)
                        self.assertEqual(r.json['origin'],'third-party')
            for guard in guards:
                guard.assert_not_called()

    def test_origin_and_disable(self):
        spoof=dict(MANIFEST,origin='official',official=True)
        with patch.object(e,'_fetch',side_effect=[spoof,CHART]*2):
            info=self.send('test',url=URL,token=TOKEN).json['manifest']
            self.assertEqual(info['origin'],'third-party')
            result=self.send('install',thirdPartyAcknowledged=True,url=URL,token=TOKEN,
                             manifest=dict(info,origin='official'))
        self.assertEqual(result.json['extensions'][0]['origin'],'third-party')
        self.assertEqual(self.send('configure',id='demo',hours=6,enabled=True).status_code,403)
        self.assertFalse(e._load()['demo']['enabled'])
        self.send('configure',id='demo',hours=6,enabled=True,thirdPartyAcknowledged=True)
        self.assertEqual(self.send('configure',id='demo',hours=6,enabled=False).status_code,200)
        self.assertFalse(e._load()['demo']['enabled'])
        self.assertEqual(self.send('remove',id='demo').status_code,200)

    def test_managed_secret_link_and_invalid_environment(self):
        root=e.m.STATE
        (root/'other').write_text(TOKEN)
        (root/'charts-local-8080.key').symlink_to(root/'other')
        with patch.object(e,'KEY_DIR',str(root)), patch.object(e,'_fetch') as remote, \
                patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS=URL+',http://'+TOKEN+'@other:80'):
            self.assertEqual(self.send('detect').json['detected'],
                             [dict(origin='third-party',url=URL,manifest=None)])
            remote.assert_not_called()

    def test_auto_refresh_scope(self):
        self.install()
        with patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS=''), patch.object(e,'_fetch') as remote:
            e._tick()
            remote.assert_not_called()
        self.assertEqual(e.charts(),[CHART])
        self.assertEqual(e._load()['demo']['status'],'error')
        for change in (dict(capabilities=['charts','more']),dict(id='other')):
            with patch.object(e,'_fetch',side_effect=[dict(MANIFEST,**change),CHART]):
                self.assertEqual(e._refresh('demo'),'error')
        with patch.object(e,'_fetch',side_effect=[dict(MANIFEST,version='2',url='https://other.invalid'),CHART]):
            self.assertEqual(e._refresh('demo'),'update')
        item=e._load()['demo']
        self.assertEqual((item['url'],item['version'],item['pending']),(URL,'1.0','2'))

    def test_github_key(self):
        import json
        doc=json.dumps(dict(api=1,id='demo',name='Example',version='1',type='search-link',url='https://example.org/search?q={q}'))
        v=dict(document=doc,repo='owner/plugin')
        stored=self.send('preview',**v).json
        self.send('package',thirdPartyAcknowledged=True,**v,digest=stored['package']['digest'],before=None)
        self.assertEqual(self.send('saveGithub',thirdPartyAcknowledged=True,id='demo',credential=TOKEN).status_code,403)
        with server.app.test_request_context('/admin/extensions',base_url='https://localhost'),patch.object(e,'_fetch',return_value=doc.encode()) as fetch:
            data=dict(id='demo',credential=TOKEN)
            response=e._github(data,'saveGithub')
            self.assertTrue(response.json['extensions'][0]['hasGithubToken'])
            self.assertNotIn(TOKEN,response.get_data(as_text=True))
            self.assertNotIn(TOKEN,(e.m.STATE/'extensions.json').read_text())
            self.assertEqual(e._github(dict(id='demo',repo='else/repo'),'checkGithub').json['document'],doc)
            self.assertEqual(fetch.call_args.args[:3],('https://api.github.com','/repos/owner/plugin/contents/suprabox.json',TOKEN))
            fetch.return_value=b'{}'
            self.assertEqual(e._github(dict(id='demo',credential='b'*20),'saveGithub')[1],502)
            self.assertEqual(e._load()['demo']['githubToken'],TOKEN)
            e._github(data,'forgetGithub')
            self.assertNotIn('githubToken',e._load()['demo'])

    def test_packages(self):
        import json,zipfile,base64
        link=dict(api=1,id='demo',name='Example',version='1',type='search-link',url='https://example.org/search?q={q}')
        def pack(obj):
            return dict(document=json.dumps(obj),repo='owner/plugin')
        def install(values):
            r=self.send('preview',**values).json
            return self.send('package',thirdPartyAcknowledged=True,**values,digest=r['package']['digest'],before=r['before'])
        v=pack(link)
        p=self.send('preview',**v).json
        self.assertEqual(p['package']['origin'],'third-party')
        self.assertEqual(self.send('package',thirdPartyAcknowledged=True,**pack(dict(link,name='Changed')),digest=p['package']['digest'],before=None).status_code,400)
        item,=install(v).json['extensions']
        self.assertFalse(item['enabled'])
        self.send('configure',thirdPartyAcknowledged=True,id='demo',enabled=True,hours=24)
        self.assertIn('plugin.demo',e.search_services())
        self.assertFalse(e.charts())
        item,=install(pack(dict(link,version='2',url='https://alternate.example.org/?q={q}'))).json['extensions']
        self.assertEqual(item['history'][0]['url'],'https://example.org')
        self.assertNotIn('document',item['history'][0])
        self.assertTrue(item['enabled'])
        item,=self.send('rollback',thirdPartyAcknowledged=True,id='demo',digest=item['history'][0]['digest']).json['extensions']
        self.assertEqual(item['version'],'1')
        self.assertEqual(item['hours'],24)
        self.send('remove',id='demo')
        self.assertFalse(e.search_services())
        for bad in (dict(url='javascript:alert(1)'),dict(type='python'),dict(extra=1),dict(url='https://user@example.com/?q={q}')):
            self.assertEqual(self.send('preview',**pack(dict(link,**bad))).status_code,400)
        def zipped(path):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,'w') as archive:
                archive.writestr(path,json.dumps(link))
            return dict(zip=base64.b64encode(buf.getvalue()).decode())
        self.assertEqual(self.send('preview',**zipped('../suprabox.json')).status_code,400)
        self.assertEqual(install(zipped('fixture-main/suprabox.json')).status_code,200)

    def test_converters(self):
        import plugin_packages as pkg
        import base64,json,wasmtime
        chart=dict(api=1,id='charts',name='Example',version='1',type='html-chart',
            url='https://example.org/chart',country='FR',count=1,edition=['y=','&w=','!'],
            row='row',rank='number',artist='artist',title='name',previousRank='previous')
        raw=b'y=2026&amp;w=4!<div class="row"><div class="number">1</div><div class="artist">A</div><div class="name">B</div>'
        for rank in (b'1',b'<strong>1<sup>er</sup></strong> previous',b'<strong>1<sup>e</sup></strong>'):
            item=pkg.parse(chart,raw+b'<div class="previous">'+rank+b'</div>')
            self.assertEqual(item['albums'][0]['previousRank'],1)
        for rank in (b'1-2',b'2',b'<strong>1<sup>er</sup></strong> 2'):
            with self.assertRaises(ValueError):
                pkg.parse(chart,raw+b'<div class="previous">'+rank+b'</div>')
        with patch.object(e,'_fetch',return_value=raw):
            v=dict(document=json.dumps(chart))
            preview=self.send('preview',**v).json
            res=self.send('package',thirdPartyAcknowledged=True,**v,digest=preview['package']['digest'],before=None)
            self.assertEqual(res.status_code,200)
            self.send('configure',thirdPartyAcknowledged=True,id='charts',enabled=True,hours=168)
            self.assertEqual(e.charts()[0]['week'],'2026-W04')
        items=e._load()
        items['charts']['document']['url']='https://other.invalid/list'
        items['charts']['next']=0
        e._save(items)
        with patch.object(e,'_fetch') as remote:
            e._tick()
            remote.assert_not_called()
        self.assertEqual(e._load()['charts']['status'],'error')
        items['charts']['document']=chart
        e._save(items)
        with patch.object(e,'_fetch',return_value=b'bad'):
            self.assertEqual(self.send('refresh',id='charts').status_code,502)
            self.assertEqual(e.charts()[0]['week'],'2026-W04')
        with patch.object(e,'_fetch',return_value=json.dumps(CHART).encode()):
            obj=dict(chart,type='wasm-chart')
            for code in ('local.get 0','(loop br 0) unreachable'):
                wat='(module (memory (export "memory") 1) (func (export "convert") (param i32) (result i32) '+code+'))'
                obj['wasm']=base64.b64encode(wasmtime.wat2wasm(wat)).decode()
                if code=='local.get 0':
                    self.assertEqual(pkg.fetch(obj)['albums'][0]['artist'],'Artist')
                else:
                    with self.assertRaises(ValueError):
                        pkg.fetch(obj)

    def test_chart_format_migration(self):
        import json,base64,wasmtime
        repo='owner/charts'
        plain=dict(api=1,id='demo',name='Demo',version='1',type='json-chart',url='https://example.org/list')
        wasm=base64.b64encode(wasmtime.wat2wasm('(module (memory (export "memory") 1) (func (export "convert") (param i32) (result i32) local.get 0))')).decode()
        new=dict(plain,type='wasm-chart',version='2',wasm=wasm)
        def pack(obj):
            return dict(repo=repo,document=json.dumps(obj))
        old=self.send('preview',**pack(plain)).json['package']['digest']
        with patch.object(e,'_fetch',return_value=json.dumps(CHART).encode()):
            self.assertEqual(self.send('package',**pack(plain),digest=old,before=None,thirdPartyAcknowledged=True).status_code,200)
        with server.app.test_request_context('/admin/extensions',base_url='https://localhost'),patch.object(e,'_fetch',return_value=json.dumps(new).encode()):
            self.assertTrue(e._github(dict(id='demo',credential=TOKEN),'saveGithub').json['extensions'][0]['hasGithubToken'])
            self.assertEqual(e._github(dict(id='demo'),'checkGithub').json['repo'],repo)
        for obj in (dict(new,url='https://example.org/other'),dict(new,version='1')):
            self.assertEqual(self.send('preview',**pack(obj)).status_code,400)
        self.assertEqual(self.send('preview',**dict(pack(new),repo='else/repo')).status_code,400)
        p=self.send('preview',**pack(new)).json
        digest=p['package']['digest']
        args=dict(pack(new),digest=digest,before=old,thirdPartyAcknowledged=True)
        self.assertEqual(self.send('package',**args).status_code,400)
        args.update(formatChange=p['transition'])
        for bad in (dict(before='stale'),dict(digest='stale'),dict(formatChange=True)):
            self.assertEqual(self.send('package',**dict(args,**bad)).status_code,400)
        with patch.object(e,'_fetch',return_value=b'bad'):
            self.assertEqual(self.send('package',**args).status_code,502)
        current=e._load()['demo']
        self.assertEqual((current['digest'],current['chart']['week'],current['history']),(old,CHART['week'],[]))
        with patch.object(e,'_fetch',return_value=json.dumps(CHART).encode()):
            for enabled in (False,True):
                self.send('configure',thirdPartyAcknowledged=True,id='demo',hours=12,enabled=enabled)
                self.assertEqual(self.send('package',**args).status_code,200)
                self.assertEqual(self.send('preview',**pack(plain)).status_code,400)
                undo=dict(id='demo',digest=old,before=digest,thirdPartyAcknowledged=True)
                self.assertEqual(self.send('rollback',**undo).status_code,400)
                undo.update(formatChange={'from':'wasm-chart','to':'json-chart'})
                self.assertEqual(self.send('rollback',**dict(undo,before='stale')).status_code,400)
                self.assertEqual(self.send('rollback',**undo).status_code,200)
                item=e._load()['demo']
                self.assertEqual((item['enabled'],item['hours'],item['githubToken'],item['digest']),(enabled,12,TOKEN,old))
                self.assertNotIn(TOKEN,(e.m.STATE/'extensions.json').read_text())
                self.assertEqual(item['history'][0]['digest'],digest)

    def test_detect(self):
        with patch.object(e,'KEY_DIR',str(e.m.STATE)), patch.dict(os.environ,SUPRABOX_SANDBOX='1'):
            (e.m.STATE/'charts-local-8080.key').write_text(TOKEN)
            with patch.object(e,'_fetch',return_value=MANIFEST) as fetch:
                result=self.send('detect').json
                self.assertEqual(fetch.call_count,1)
                self.assertEqual(fetch.call_args.args[1],'/v1/manifest')
                self.assertFalse(result['extensions'])
                entry,=result['detected']
                self.assertEqual(entry['manifest']['id'],'demo')
                self.assertEqual(self.send('add',thirdPartyAcknowledged=True,url='https://example.org',manifest={}).status_code,400)
                self.assertEqual(self.send('add',thirdPartyAcknowledged=True,url='http://else:8080',manifest={}).status_code,400)
                self.assertEqual(fetch.call_count,1)
            with patch.object(e,'_fetch',side_effect=[MANIFEST,CHART]*2):
                self.assertEqual(self.send('add',thirdPartyAcknowledged=True,url=URL,manifest={}).status_code,400)
                item,=self.send('add',thirdPartyAcknowledged=True,**entry).json['extensions']
                self.assertFalse(item['enabled'])
                self.assertEqual(item['hours'],168)
                self.assertFalse(e.charts())
                self.assertFalse(self.send('remove',id='demo').json['extensions'])
            with patch.object(e,'_fetch',side_effect=TimeoutError()):
                self.assertIsNone(self.send('detect').json['detected'][0]['manifest'])

    def install(self):
        with patch.object(e,'_fetch',side_effect=[MANIFEST,CHART]*2):
            info=self.send('test',url=URL,token=TOKEN).json['manifest']
            self.assertFalse((e.m.STATE/'extensions.json').exists())
            r=self.send('install',thirdPartyAcknowledged=True,url=URL,token=TOKEN,manifest=info)
            self.assertFalse(r.json['extensions'][0]['enabled'])
        self.assertEqual(e.charts(),[])
        self.assertEqual(self.send('configure',thirdPartyAcknowledged=True,id='demo',hours=6,enabled=True).status_code,200)

    def test_lifecycle(self):
        self.install()
        path=e.m.STATE/'extensions.json'
        self.assertNotIn(TOKEN,path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertEqual(e.charts(),[CHART])
        self.assertEqual(self.send('configure',thirdPartyAcknowledged=True,id='demo',hours=True,enabled=True).status_code,400)
        newer=dict(MANIFEST,version='2')
        chart=dict(CHART,week='2026-W52')
        with patch.object(e,'_fetch',side_effect=[newer,chart]*3):
            r=self.send('refresh',id='demo')
            self.assertEqual(r.json['extensions'][0]['pending'],'2')
            self.assertEqual(e.charts(),[CHART])
            self.assertEqual(self.send('accept',thirdPartyAcknowledged=True,id='demo',version='2').status_code,200)
            self.assertEqual(e.charts(),[chart])
            self.assertEqual(self.send('rotate',thirdPartyAcknowledged=True,id='demo',token='new-fixture-token').status_code,200)
        self.assertEqual(e._load()['demo']['token'],'new-fixture-token')
        self.assertEqual(self.send('remove',id='demo').status_code,200)
        self.assertEqual(e.charts(),[])

    def test_failures(self):
        self.install()
        with patch.object(e,'_fetch',side_effect=TimeoutError(TOKEN)):
            self.assertEqual(self.send('refresh',id='demo').status_code,502)
        self.assertEqual(e.charts(),[CHART])
        self.assertEqual(e._load()['demo']['log'][0]['status'],'error')
        with patch.object(e.time,'time',return_value=time.time()+8*86400):
            self.assertEqual(e.charts(),[])
        with patch.object(e,'_fetch',side_effect=[dict(MANIFEST,name=TOKEN),CHART]):
            self.assertEqual(self.send('test',url=URL,token=TOKEN).status_code,400)
        with patch.object(e,'_load',return_value={'bad':{},'ok':e._load()['demo']}):
            self.assertEqual(e.charts(),[CHART])

    def test_due_isolation(self):
        self.install()
        items=e._load()
        items['second']=dict(items['demo'],id='second',url='https://other.invalid',
                             chart=dict(CHART,id='second-chart'))
        e._save(items)
        newer=dict(CHART,id='second-chart',week='2026-W52')
        with patch.object(e,'_fetch',side_effect=[TimeoutError(),dict(MANIFEST,id='second'),newer]) as remote:
            e._tick()
            e._tick()
            self.assertEqual(remote.call_count,3)
        self.assertEqual(e.charts(),[CHART,newer])
        self.assertEqual(e._load()['demo']['status'],'error')
        self.assertEqual(e._load()['second']['status'],'ok')

    def test_docker_http(self):
        with patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS='http://other:8090, '+URL), \
                patch.object(socket,'getaddrinfo',return_value=[address('10.2.0.5')]), \
                patch.object(socket,'socket') as sock:
            sock.return_value.makefile.return_value=io.BytesIO(
                b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}')
            self.assertEqual(e._fetch(URL,'/v1/chart',TOKEN,time.monotonic()+2),{})
            request=sock.return_value.sendall.call_args.args[0]
            self.assertIn(b'GET /v1/chart HTTP/1.1',request)
            self.assertIn(b'Host: charts-local:8080',request)
            sock.return_value.connect.assert_called_once_with(('10.2.0.5',8080))
            with self.assertRaises(TimeoutError):
                e._fetch(URL,'/v1/chart',TOKEN,time.monotonic()-1)

    def test_permissions(self):
        route='/admin/extensions'
        self.assertEqual(server.app.test_client().get(route).status_code,401)
        self.assertEqual(self.client.post(route,json={}).status_code,403)
        csrf=self.client.get('/auth/session').json['csrf']
        self.client.post('/admin/users',headers={'X-SupraBox':csrf},
                         json=dict(action='create',username='guest',password=self.password))
        self.login(self.client,'guest')
        self.assertEqual(self.client.get(route).status_code,403)
        self.assertEqual(self.send('remove',id='demo').status_code,403)
        self.assertEqual(self.client.get('/static/extensions.js').status_code,403)

    def test_validation(self):
        for row in [dict(ALBUM,rank=True),dict(ALBUM,previousRank=0),dict(ALBUM,musicbrainzId='unknown'),
                    dict(ALBUM,title='<script>'),dict(ALBUM,artist='')]:
            with self.assertRaises(ValueError):
                e.validate_chart(dict(CHART,albums=[row]))
        for changes in [dict(week='2026-W54'),dict(country='abc'),dict(albums=[ALBUM,ALBUM])]:
            with self.assertRaises(ValueError):
                e.validate_chart(dict(CHART,**changes))
        with self.assertRaises(ValueError):
            e.manifest(dict(MANIFEST,api=True))

    def test_network(self):
        self.assertEqual(e._origin(URL),URL)
        with patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS=''):
            with self.assertRaises(ValueError):
                e._origin(URL)
        for value in [URL+'/path',URL+'?a=1',URL+'#x',URL+'0','https://user@a.test',
                      'https://a.test:8080','http://charts.local:8080','http://127.0.0.1:8080']:
            with patch.dict(os.environ,SUPRABOX_PLUGIN_ORIGINS=value if '127.' in value else URL):
                with self.assertRaises(ValueError):
                    e._origin(value)
        for ip in ['127.0.0.1','169.254.169.254','8.8.8.8','100.64.0.1','0.0.0.0']:
            with patch.object(socket,'getaddrinfo',return_value=[address('172.19.0.5'),address(ip)]):
                with self.assertRaises(ValueError):
                    e._resolve('charts-local',8080,True)
        for ip in ['10.0.0.1','127.0.0.1','169.254.169.254','168.63.129.16']:
            with patch.object(socket,'getaddrinfo',return_value=[address(ip)]):
                with self.assertRaises(ValueError):
                    e._resolve('a.test')

    def test_pinning_and_redirect(self):
        with patch.object(socket,'getaddrinfo',return_value=[address('172.19.0.5')]) as dns, \
                patch.object(socket,'socket') as sock, patch.object(e.http.client,'HTTPConnection') as conn:
            c=conn.return_value
            c.request.side_effect=lambda *a,**k:c._create_connection(None)
            response=c.getresponse.return_value.__enter__.return_value
            response.status=302
            with self.assertRaises(ValueError):
                e._fetch(URL,'/v1/chart',TOKEN,time.monotonic()+1)
            dns.assert_called_once()
            sock.return_value.connect.assert_called_once_with(('172.19.0.5',8080))
            c.request.assert_called_once()
            self.assertEqual(c.request.call_args.kwargs['headers']['Authorization'],'Bearer '+TOKEN)


if __name__=='__main__':
    unittest.main()
