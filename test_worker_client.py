"""Core queue contract. Nothing leaves a private temporary directory."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import worker_client as client


class QueueTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.root = base/'jobs'
        self.root.mkdir()
        self.source = base/'Artist - Title.FLAC'
        self.source.write_bytes(b'fake audio')
        self.dest = base/'empty'
        self.dest.mkdir()
        env = patch.dict(os.environ, SUPRABOX_JOBS_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)
        limits = patch.multiple(client, _TIMEOUT=2, _POLL=.005)
        limits.start()
        self.addCleanup(limits.stop)

    def call(self, operation='probe', options=None):
        return client.submit(operation, self.source, self.dest, options or {})

    def respond(self, reply, operation='probe', output=None):
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(self.call, operation)
            while True:
                if future.done():
                    return future.result()
                request = next(self.root.glob('*/request.json'), None)
                if request:
                    break
                time.sleep(.002)
            job = request.parent
            self.assertRegex(job.name, '^[a-f0-9]{32}$')
            self.assertEqual(json.loads(request.read_text()),
                             dict(operation=operation, options={}, source='input'+self.source.suffix.lower()))
            self.assertEqual((job/('input'+self.source.suffix.lower())).read_bytes(), self.source.read_bytes())
            self.assertFalse((job/'.request.tmp').exists())
            out = job/'out'
            out.mkdir()
            if output:
                output(out)
            tmp = job/'response.tmp'
            if reply is None:
                tmp.symlink_to(self.source)
            else:
                tmp.write_text(reply)
            tmp.replace(job/'result.json')
            return future.result()

    def test_extract(self):
        def output(out):
            (out/'album').mkdir()
            (out/'album'/'01.flac').write_bytes(b'track')
        self.source = self.source.rename(self.source.with_suffix('.zip'))
        with self.assertRaises(client.WorkerError):
            self.respond('{"ok":true,"result":{"files":["other"]}}','extract',output)
        self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(self.respond('{"ok":true,"result":{"files":["album/01.flac"]}}', 'extract', output), {'files':['album/01.flac']})
        self.assertEqual((self.dest/'album/01.flac').read_bytes(), b'track')
        self.assertFalse(list(self.root.iterdir()))

    def test_opt_in_and_paths(self):
        self.assertTrue(client.enabled())
        with patch.dict(os.environ, SUPRABOX_JOBS_DIR=''):
            self.assertFalse(client.enabled())
            with self.assertRaises(client.WorkerError):
                self.call()
        for op, options in [('other',{}),('encode',{'nested':['../private']}),
                            ('probe',{'source':'/archive/a'}),('probe',{'x':float('nan')})]:
            with self.assertRaises(client.WorkerError):
                self.call(op, options)
        link = self.root.parent/'link.flac'
        link.symlink_to(self.source)
        with self.assertRaises(client.WorkerError):
            client.submit('probe',link,self.dest,{})
        (self.dest/'existing').touch()
        with self.assertRaises(client.WorkerError):
            self.call()
        self.assertFalse(list(self.root.iterdir()))

    def test_audio_manifest(self):
        def output(out):
            (out/'audio.opus').write_bytes(b'track')
        info = dict(codec='opus', file='audio.opus', bytes=5)
        for override in ({'bytes':6},{'file':'other.opus'},{'codec':'mp3'}):
            reply = json.dumps(dict(ok=True,result={**info,**override}))
            with self.assertRaises(client.WorkerError):
                self.respond(reply,'encode',output)
            self.assertFalse(list(self.dest.iterdir()))
        self.assertEqual(self.respond(json.dumps(dict(ok=True,result=info)),'encode',output),info)

    def test_bad_replies(self):
        for raw in [None,'{','{"ok":false,"error":"private path"}','{"ok":1,"result":{}}',
                    '{"ok":true,"result":{"/tmp":1}}','{"ok":true,"result":[]}',
                    '{"ok":false,"ok":true,"result":{}}','{"ok":true,"result":{"v":NaN}}',
                    'x'*(client._LIMIT+1)]:
            with self.assertRaises(client.WorkerError) as err:
                self.respond(raw)
            self.assertNotIn('private path', str(err.exception))
            self.assertFalse(list(self.root.iterdir()))

    def test_unsafe_outputs(self):
        def output(out):
            (out/'a').touch()
            (out/'b').symlink_to(self.source)
        def linked(out):
            os.link(self.source,out/'b')
        def redirected(out):
            out.rmdir()
            out.symlink_to(self.dest)
        for callback in (output,linked,redirected):
            with self.assertRaises(client.WorkerError):
                self.respond('{"ok":true,"result":{}}','encode',callback)
            self.assertFalse(list(self.dest.iterdir()))
            self.assertFalse(list(self.root.iterdir()))
            self.assertEqual(self.source.read_bytes(), b'fake audio')

    def test_changed_source_and_unexpected_probe_output(self):
        for callback in (lambda out: self.source.write_bytes(b'changed'), lambda out: (out/'extra').touch()):
            self.source.write_bytes(b'fake audio')
            with self.assertRaises(client.WorkerError):
                self.respond('{"ok":true,"result":{"integrity":"ok"}}', output=callback)
            self.assertFalse(list(self.dest.iterdir()))
            self.assertFalse(list(self.root.iterdir()))

    def test_independent_clients_after_worker_restart(self):
        # Both requests survive a worker stop before the atomic result rename.
        with ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(self.call, 'probe', {'flac':flag}) for flag in (True, False)]
            deadline = time.monotonic()+1
            while time.monotonic() < deadline:
                requests = list(self.root.glob('*/request.json'))
                if len(requests) == 2:
                    break
                time.sleep(.005)
            self.assertEqual(len(requests), 2)
            for request in requests:
                (request.parent/'result.tmp').write_bytes(b'{')
            time.sleep(.02)
            self.assertFalse(any(f.done() for f in calls))
            for request in reversed(requests):
                options = json.loads(request.read_text())['options']
                (request.parent/'out').mkdir()
                tmp = request.parent/'result.tmp'
                tmp.write_text(json.dumps(dict(ok=True,result=options)))
                tmp.replace(request.parent/'result.json')
            self.assertEqual([f.result()['flac'] for f in calls], [True,False])
        self.assertFalse(list(self.root.iterdir()))

    def test_timeout_and_orphans(self):
        stale, active, unknown = [self.root/(c*32) for c in 'abc']
        for d in (stale, active, unknown):
            d.mkdir()
        for d in (stale, active):
            (d/'.core').touch()
            os.utime(d/'.core',(1,1))
        with (active/'.core').open() as lease, patch.object(client,'_TIMEOUT',.02):
            client.fcntl.flock(lease,client.fcntl.LOCK_EX)
            with self.assertRaisesRegex(client.WorkerError,'Délai'):
                self.call()
        self.assertEqual(set(self.root.iterdir()), {active,unknown})
        self.assertEqual(self.respond('{"ok":true,"result":{"ok":1}}'),{'ok':1})
        self.assertEqual(set(self.root.iterdir()), {unknown})


if __name__ == '__main__':
    unittest.main()
