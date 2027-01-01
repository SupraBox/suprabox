"""Synthetic retention dates, route cost and provider boundaries."""
from contextlib import contextmanager
import json
from pathlib import Path, PurePosixPath
import tempfile
import statistics
import threading
import time
import unittest
from unittest.mock import Mock, patch

import session_fixture
import server
import performance
import community
import jelly
import ollama_client
import pipeline as m
import trash


class Prefs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(m,'STATE',Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        self.client = server.app.test_client()

    def lot(self, number, tracks=1):
        folder = trash.root()/format(number,'032x')
        folder.mkdir(parents=True)
        rows = [dict(root='library',rel=f'album/{i}.opus',stamp=[123,0,0,0]) for i in range(tracks)]
        (folder/'manifest.json').write_text(json.dumps(dict(time=1000+number,artist='A',album='B',rows=rows)))
        return folder

    def get(self):
        r = self.client.get('/preferences',auth=('admin','test'))
        self.assertEqual(r.status_code,200)
        return r.json

    def test_retention(self):
        self.assertEqual(self.get()['trash'],[])
        first = self.lot(1)
        self.lot(2)
        (trash.root()/('a'*32)).symlink_to(first)
        fake = trash.root()/('b'*32)
        fake.mkdir()
        (fake/'manifest.json').symlink_to(first/'manifest.json')
        with patch.object(performance,'cache',create=True) as cache:
            self.assertEqual(self.get()['trash'],[1002,1001])
            with patch.object(trash,'summary',side_effect=AssertionError), patch.object(trash.os,'scandir',side_effect=AssertionError):
                self.assertEqual(self.get()['trash'],[1002,1001])
            hits = [c.args for c in cache.call_args_list if c.args[0]=='trash_dates']
            self.assertEqual(hits,[('trash_dates',False),('trash_dates',True)])
        trash.remove_entry(first)
        self.assertEqual(self.get()['trash'],[1002])
        self.lot(3)
        self.assertEqual(self.get()['trash'],[1003,1002])

    def test_cache_isolation(self):
        folder = self.lot(9)
        dates = trash.timestamps()
        dates.clear()
        self.assertEqual(trash.timestamps(),[1009])
        manifest = folder/'manifest.json'
        old = trash.summary()[0]['version']
        manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()),time=2222)))
        self.assertNotEqual(trash.summary()[0]['version'],old)
        with patch.object(trash.time,'monotonic',return_value=time.monotonic()+31):
            self.assertEqual(trash.timestamps(),[2222])
        with tempfile.TemporaryDirectory() as tmp, patch.object(m,'STATE',Path(tmp)):
            self.lot(7)
            self.assertEqual(trash.timestamps(),[1007])

    def test_provider_boundaries(self):
        calls = []
        @contextmanager
        def record(kind):
            calls.append((kind,threading.get_ident()))
            yield
        with patch.object(performance,'measure',record,create=True):
            with patch.object(community.session,'request') as remote:
                remote.return_value.status_code=200
                community.remote('mb','https://example.invalid')
                community.remote('lb','https://example.invalid')
            config = dict(url='https://example.invalid',key='fixture')
            response = Mock(status_code=200)
            response.json.return_value = [dict(CollectionType='music',Locations=['/media'],
                                               ItemId='a'*32)]
            with patch.object(jelly.requests,'get',return_value=response), \
                    patch.object(jelly.requests,'post',return_value=Mock(status_code=204)):
                self.assertEqual(jelly._request_scan(config,PurePosixPath('/media')),'')
            with patch.object(ollama_client,'_exchange',return_value={'models':[]}):
                self.assertEqual(ollama_client.discover('http://ollama:11434'),[])
        self.assertEqual(calls,[(kind,threading.get_ident()) for kind in
                                 ('musicbrainz','jellyfin','jellyfin','ollama')])

    def test_many_lots(self):
        for i in range(300):
            self.lot(i,20)
        def legacy():
            return [job['time'] for job in trash.summary()]
        expected = legacy()

        def sample():
            elapsed = []
            for _ in range(15):
                start = time.perf_counter()
                response = self.get()
                elapsed.append((time.perf_counter()-start)*1000)
                self.assertEqual(response['trash'],expected)
            return statistics.median(elapsed)

        with patch.object(trash,'timestamps',legacy):
            baseline = self.get()  # Authenticate outside the measured requests.
            before = sample()
        self.assertEqual(self.get(),baseline)
        with patch.object(trash.os,'scandir',side_effect=AssertionError):
            warm = sample()
        print(f'300 lots · GET médian avec résumé {before:.2f} ms · GET chaud {warm:.2f} ms')


if __name__ == '__main__':
    unittest.main()
