"""Offline package boundary tests against the actual isolated conversion process."""
import base64
import io
import json
from pathlib import Path
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

import wasmtime
import plugin_packages as pkg

BASE = dict(api=1,id='example',name='Example',version='1',type='json-chart',
            url='https://example.org/chart')
ALBUM = dict(rank=1,title='Example',artist='Artist')
CHART = dict(country='FR',week='2026-W51',albums=[ALBUM])
RAW = json.dumps(CHART).encode()


def wasm(code='local.get 0', pages=1, extra='', signature='(param i32) (result i32)'):
    wat = f'(module {extra} (memory (export "memory") {pages}) (func (export "convert") {signature} {code}))'
    return base64.b64encode(wasmtime.wat2wasm(wat)).decode()


def package(**changes):
    return pkg.read(dict(document=json.dumps(dict(BASE,**changes))))[1]


def fetch(doc, data=RAW):
    with patch.object(pkg.e,'_fetch',return_value=data) as source:
        result = pkg.fetch(doc)
        source.assert_called_once()
        assert source.call_args.args[:3]==('https://example.org','/chart',None)
        return result


class Isolation(unittest.TestCase):
    def test_manifest(self):
        for change in (dict(api=True),dict(type='script'),dict(permissions=[]),
                       dict(capabilities=['charts']),dict(wasm=''),dict(url='https://127.0.0.1/x'),
                       dict(url='https://example.org//x'),dict(url='https://example.org/x#')):
            with self.subTest(change=change),self.assertRaises(ValueError):
                package(**change)
        doc=json.dumps(BASE)
        for body in (dict(document=doc,zip=''),dict(document=doc,repo=False),
                     dict(document='{"id":"other",'+doc[1:]),dict(document=' '*pkg.MAX+doc),
                     dict(zip='A'*(pkg.MAX_ZIP*2))):
            with self.assertRaises(ValueError):
                pkg.read(body)
        link=package(type='search-link',url='https://example.org/search?q={q}')
        with patch.object(pkg.e,'_fetch') as source:
            self.assertIsNone(pkg.fetch(link))
            with self.assertRaises(ValueError):
                pkg.fetch(dict(BASE,type='unknown'))
            source.assert_not_called()

    def test_zip(self):
        for mode,body in ((stat.S_IFLNK,json.dumps(BASE)),(stat.S_IFREG,' '*pkg.MAX+json.dumps(BASE))):
            buf=io.BytesIO()
            with zipfile.ZipFile(buf,'w') as archive:
                entry=zipfile.ZipInfo('suprabox.json')
                entry.external_attr=mode<<16
                archive.writestr(entry,body,compress_type=zipfile.ZIP_DEFLATED)
            with self.assertRaises(ValueError):
                pkg.read(dict(zip=base64.b64encode(buf.getvalue()).decode()))

    def test_json(self):
        self.assertEqual(fetch(package(),RAW.ljust(pkg.e.LIMIT))['albums'],[ALBUM])
        for raw in (RAW.ljust(pkg.e.LIMIT+1),RAW.replace(b'"rank": 1',b'"rank":0,"rank":1'),
                    RAW.replace(b'"rank": 1',b'"rank":NaN'),json.dumps(dict(CHART,extra=1)).encode(),
                    json.dumps(dict(CHART,albums=[dict(ALBUM,command='ignored')])).encode()):
            with self.assertRaises(ValueError):
                fetch(BASE,raw)

    def test_artwork(self):
        import weekly_charts as charts
        from flask import Flask
        from PIL import Image
        path='/wp-content/uploads/2026/12/example.jpg'
        def extract(value):
            return fetch(BASE,json.dumps(dict(CHART,albums=[dict(ALBUM,coverPath=value)])).encode())
        for bad in ['//example.org/a.jpg','/wp-content/uploads/../a.jpg',path+'?q=a',
                    path+'#bad',path+'%20.jpg',path+'.svg','/private.png',True]:
            self.assertNotIn('coverPath',extract(bad)['albums'][0])
        chart=extract(path)
        self.assertEqual(chart['albums'][0]['coverPath'],path)
        with patch.object(charts.c,'store') as store:
            charts.save(chart)
            url=store.call_args.args[1]['albums'][0]['cover']
        self.assertTrue(url.startswith('/discover/art/plugin.example/'))
        app=Flask(__name__)
        app.register_blueprint(pkg.e.bp)
        client=app.test_client()
        item=dict(enabled=True,chart=chart,document=BASE)
        buf=io.BytesIO()
        Image.new('RGB',(800,600)).save(buf,'JPEG')
        pkg.e._thumbnail.cache_clear()
        with patch.object(pkg.e,'_load',return_value={'example':item}),patch.object(pkg.e,'_fetch') as remote:
            self.assertEqual(client.get(url+'x').status_code,404)
            remote.assert_not_called()
            remote.return_value=b'<svg/>'
            self.assertEqual(client.get(url).status_code,404)
            remote.return_value=buf.getvalue()
            result=client.get(url)
            self.assertEqual(result.mimetype,'image/jpeg')
            self.assertEqual(Image.open(io.BytesIO(result.data)).size,(300,225))
            self.assertEqual(remote.call_args.args[:3],('https://example.org',path,None))
            self.assertEqual(client.get(url,headers={'If-None-Match':result.headers['ETag']}).status_code,304)
            item['enabled']=False
            self.assertEqual(client.get(url).status_code,404)
            self.assertEqual(remote.call_count,2)

    def test_html(self):
        doc=package(type='html-chart',country='FR',count=1,edition=['y=','&w=','!'],
                    row='r',rank='n',title='t',artist='a',previousRank='p')
        page=b'y=2026&amp;w=1!<div class="r"><div class="n">1</div><div class="a">A</div><div class="t">B</div>'
        self.assertEqual(fetch(doc,page)['week'],'2026-W01')
        for bad in (page[:-6],page+page,page.replace(b'>1<',b'>+1<'),page+b'<div class="p">2x</div>'):
            with self.assertRaises(ValueError):
                fetch(doc,bad)

    def test_abi(self):
        for module in (wasm(extra='(import "wasi_snapshot_preview1" "random_get" (func))'),
                       wasm(extra='(import "env" "host" (global i32))'),wasm(pages=257),
                       wasm('i64.const 1',signature='(param i32) (result i64)'),
                       base64.b64encode(b'\0asm').decode()):
            with self.assertRaises(ValueError):
                package(type='wasm-chart',wasm=module)
        # Preview must not instantiate the module or run its start function.
        doc=package(type='wasm-chart',wasm=wasm(extra='(func $s unreachable) (start $s)'))
        with self.assertRaises(ValueError):
            fetch(doc)

    def test_budgets(self):
        doc=package(type='wasm-chart',wasm=wasm(pages=32))
        self.assertEqual(fetch(doc,RAW.ljust(pkg.e.LIMIT))['albums'],[ALBUM])
        with self.assertRaises(ValueError):
            fetch(doc,RAW.ljust(pkg.e.LIMIT+1))
        for code in ('i32.const 0','i32.const -1','i32.const 65537','(loop br 0) unreachable',
                     'i32.const 256 memory.grow i32.const -1 i32.eq if unreachable end local.get 0'):
            with self.subTest(code=code),self.assertRaises(ValueError):
                fetch(dict(doc,wasm=wasm(code)))
        with self.assertRaises(ValueError):
            fetch(dict(doc,wasm=wasm(extra='(table 4097 funcref)')))
        with patch.object(subprocess,'run',side_effect=subprocess.TimeoutExpired('worker',6)) as run:
            with self.assertRaises(ValueError):
                fetch(doc)
            self.assertEqual(run.call_args.kwargs['timeout'],6)
            self.assertEqual(run.call_args.kwargs['env'],{'HOME':'/tmp'})
            run.reset_mock()
            with self.assertRaises(ValueError):
                fetch(doc,b'x'*(pkg.MAX_INPUT+1))
            run.assert_not_called()

    def test_worker_stdin(self):
        command=[sys.executable,'-I','-O',str(Path(pkg.__file__).with_name('plugin_worker.py'))]
        module=wasm('i32.const 1',pages=256).encode()
        accepted=subprocess.run(command,input=module+b'\n'+b'x'*pkg.MAX_INPUT,capture_output=True,timeout=6)
        self.assertEqual((accepted.returncode,accepted.stdout),(0,b'x'))
        for data in (b'A'*(pkg.MAX+1)+b'\nx',module+b'\n'+b'x'*(pkg.MAX_INPUT+1),
                     wasm(extra='(import "env" "unused" (func))').encode()+b'\nx'):
            proc=subprocess.run(command,input=data,capture_output=True,timeout=6)
            self.assertNotEqual(proc.returncode,0)
            self.assertEqual(proc.stdout,b'')


if __name__=='__main__':
    unittest.main()
