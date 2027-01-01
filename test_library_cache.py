"""Offline RC3 regressions: temporary private state, synthetic covers and reports."""
from contextlib import closing
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from flask import Flask
from PIL import Image
import access_policy
import catalog
import health_ui as health
import library_ui as lib
import pipeline as m


def jpeg(color):
    data=BytesIO()
    Image.new('RGB',(480,480),color).save(data,'JPEG')
    return data.getvalue()


class LibraryCache(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root=Path(tmp.name).resolve()
        mounts=patch.multiple(m,STATE=root,ARCHIVE=root,LIBRARY=root)
        mounts.start()
        self.addCleanup(mounts.stop)
        self.file=root/'1.flac'
        self.file.write_bytes(b'fixture')
        self.f=dict(root='archive',rel=self.file.name,id='a'*32,stamp=catalog.stamp(self.file))
        self.snapshot=dict(time=1,errors=[],files={self.f['id']:self.f})
        self.albums={'album':dict(cover=self.f['id'])}
        view=patch.multiple(lib,data=self.snapshot,albums=self.albums,state=dict(revision=1))
        view.start()
        self.addCleanup(view.stop)
        app=Flask(__name__)
        app.testing=True
        app.before_request(access_policy.guard)
        app.register_blueprint(lib.bp)
        app.register_blueprint(health.bp)
        self.client=app.test_client()
        self.actor=dict(id='one',role='user',username='fixture',provider='local')
        auth=patch.object(access_policy.accounts,'current_user',return_value=self.actor)
        self.auth=auth.start()
        self.addCleanup(auth.stop)
        self.url='/collection/cover/'+self.f['id']

    def test_persistent_revalidation_and_rights(self):
        with patch.object(catalog.mutagen,'File',return_value=None),patch.object(catalog,'picture',return_value=jpeg('red')):
            response=self.client.get(self.url)
        self.assertEqual(response.status_code,200)
        self.assertEqual(Image.open(BytesIO(response.data)).size,(380,380))
        self.assertTrue(response.cache_control.private and response.cache_control.no_cache)
        self.assertIn('Cookie',response.vary)
        validators={'If-None-Match':response.headers['ETag']}
        catalog._embedded_thumbnail.cache_clear()
        with patch.object(catalog.mutagen,'File',side_effect=AssertionError) as read:
            self.assertEqual(self.client.get(self.url).data,response.data)
            hit=self.client.get(self.url,headers=validators)
            self.assertEqual((hit.status_code,hit.data),(304,b''))
            self.assertEqual(self.client.head(self.url,headers=validators).status_code,304)
            self.auth.return_value=None
            self.assertEqual(self.client.get(self.url,headers=validators).status_code,401)
            self.auth.return_value=self.actor
            self.assertEqual(self.client.get('/collection/tags/'+self.f['id']).status_code,403)
            self.file.write_bytes(b'replaced')
            self.assertEqual(self.client.get(self.url,headers=validators).status_code,409)
            read.assert_not_called()
        self.f['stamp']=catalog.stamp(self.file)
        with patch.object(catalog.mutagen,'File',return_value=None),patch.object(catalog,'picture',return_value=jpeg('blue')):
            updated=self.client.get(self.url,headers=validators)
            self.assertEqual(updated.status_code,200)
            self.assertNotEqual(updated.data,response.data)
            self.file.unlink()
            self.file.symlink_to(m.STATE/'another')
            self.assertEqual(self.client.get(self.url).status_code,409)

    def test_external_priority_and_removal(self):
        folder=m.STATE/'folder.jpg'
        folder.write_bytes(jpeg('red'))
        with patch.object(catalog.mutagen,'File',return_value=None),patch.object(catalog,'picture',return_value=None):
            initial=self.client.get(self.url)
            self.assertEqual(initial.status_code,200)
            cover=m.STATE/'cover.jpg'
            cover.write_bytes(jpeg('blue'))
            validators={'If-None-Match':initial.headers['ETag']}
            changed=self.client.get(self.url,headers=validators)
            self.assertEqual(changed.status_code,200)
            self.assertNotEqual(initial.data,changed.data)
            cover.write_bytes(jpeg('green'))
            self.assertNotEqual(changed.data,self.client.get(self.url).data)
            folder.unlink()
            cover.unlink()
            cover.symlink_to(self.file)
            self.assertEqual(self.client.get(self.url,headers=validators).status_code,409)

    def test_ceiling_corruption_and_read_only(self):
        with patch.object(catalog,'_COVER_COUNT',2),patch.object(catalog,'_embedded_thumbnail',return_value=jpeg('red')):
            for i in range(5):
                self.file.write_bytes(bytes(i+1))
                self.f['stamp']=catalog.stamp(self.file)
                self.assertEqual(self.client.get(self.url).status_code,200)
            path=catalog._cover_db()
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM covers').fetchone()[0],2)
                db.execute("UPDATE covers SET jpeg=x'00'")
                db.commit()
            self.assertEqual(self.client.get(self.url).data,jpeg('red'))
            with patch.object(catalog,'_cover_db',side_effect=PermissionError):
                self.assertEqual(self.client.get(self.url).status_code,200)

    def test_byte_limit(self):
        # A low page ceiling exercises eviction with very few writes.
        import hashlib
        with patch.object(catalog,'_COVER_BYTES',1024**2):
            data=bytes(64000)
            digest=hashlib.sha256(data).hexdigest()
            for i in range(50):
                catalog._store_cover(str(i),None,digest,data)
            self.assertLessEqual(catalog._cover_db().stat().st_size,1024**2)
            self.assertIsNotNone(catalog._stored_cover('49'))
            self.assertIsNone(catalog._stored_cover('0'))

    def test_nonblocking_preheat(self):
        started=threading.Event()
        release=threading.Event()
        def slow(f):
            started.set()
            release.wait(5)
        with patch.object(catalog,'cached_thumbnail',side_effect=slow) as render, \
             patch.object(catalog,'scan',return_value=self.snapshot), \
             patch.object(catalog,'groups',return_value=self.albums),patch.object(lib.insights,'record'):
            start=time.monotonic()
            lib.refresh()
            self.assertLess(time.monotonic()-start,1)
            self.assertTrue(started.wait(2))
            worker=lib._warm_thread
            lib.refresh()
            lib.refresh()
            self.assertIs(worker,lib._warm_thread)
            release.set()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertEqual(render.call_count,2)

    def test_health_cache_and_invalidation(self):
        url='/maintenance/health'
        self.assertEqual(self.client.get(url).status_code,403)
        self.actor['role']='admin'
        p=m.STATE/'health.json'
        report=dict(time=1,indexed=1,files=1,deep=False,flagged=1,savings=0,
                    findings=[],pairs=[dict(folder='same',otherFolder='same')])
        p.write_text(json.dumps(report))
        with patch.object(health,'_read_report',wraps=health._read_report) as read:
            self.assertEqual(self.client.get(url+'?summary=1').json['report']['duplicates'],0)
            full=self.client.get(url)
            self.assertEqual(full.json['report']['sharedFolders'],report['pairs'])
            self.assertEqual(self.client.get(url).data,full.data)
            with patch.object(lib,'writable',return_value=False):
                self.assertEqual(self.client.get(url).json['writable'],[])
            self.assertEqual(read.call_count,1)
            lib.state['revision']+=1
            self.client.get(url)
            self.assertEqual(read.call_count,2)
            p.write_text(json.dumps(dict(report,flagged=2)))
            self.assertEqual(self.client.get(url).json['report']['flagged'],2)
            self.assertEqual(read.call_count,3)
            with patch.dict(health.state,running=True):
                self.assertIsNone(self.client.get(url).json['report'])
            p.write_text('{')
            self.assertIsNone(self.client.get(url).json['report'])
            p.unlink()
            self.assertIsNone(self.client.get(url).json['report'])


if __name__=='__main__':
    unittest.main()
