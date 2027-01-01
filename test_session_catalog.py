"""Offline Flask requests, synthetic index, no persistent queue or service."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask, jsonify, request

import accounts
import catalog
import community
import library_ui
import pipeline
import queue_resume
import session_catalog


class SessionCatalog(unittest.TestCase):
    def setUp(self):
        def use(ctx):
            self.addCleanup(ctx.stop)
            return ctx.start()

        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.state = base/'state'
        self.state.mkdir()
        use(patch.multiple(pipeline, STATE=self.state, ARCHIVE=base/'archive', LIBRARY=base/'library'))
        use(patch.object(accounts, 'current_user', return_value={'id':'demo'}))
        use(patch.object(community, 'cache', {}))
        self.index = {}
        use(patch.object(library_ui, 'data', dict(files=self.index)))
        self.a = self.add('one.opus', 'Opus', 1)
        self.master = self.add('one.flac', 'FLAC', 1)
        self.b = self.add('two.mp3', 'MP3', 2)
        self.scope = dict(actor='demo', profileIds=['local'])
        app = Flask(__name__)
        app.testing = True
        app.config['QUEUE_RESUME_ACCESS'] = lambda: self.scope

        @app.post('/mirror')
        def mirror():
            return jsonify(session_catalog.resolve(request.get_json()))

        self.client = app.test_client()

    def add(self, name, codec, n):
        root = 'archive' if codec == 'FLAC' else 'library'
        path = catalog.ROOTS()[root]/name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'fixture')
        fid = catalog.key(root+'/'+name)
        self.index[fid] = dict(id=fid, title=f'Title {n}', artist='Studio', album='Rivages', seconds=123.5,
                               root=root, rel=name, codec=codec, stamp=catalog.stamp(path),
                               release='album', recording=str(n), disc=1, n=n)
        return fid

    def post(self, files):
        response = self.client.post('/mirror', json=files)
        self.assertNotIn('Set-Cookie', response.headers)
        self.assertEqual(list(self.state.iterdir()), [])
        return response

    def test_duplicates_and_variants(self):
        files = [self.b, self.a, self.b, self.a]
        response = self.post(files)
        self.assertEqual(response.status_code, 200)
        rows = response.json
        self.assertEqual([row['fileId'] for row in rows], files)
        self.assertEqual(set(rows[1]), {'fileId','title','artist','album','durationMs','codec','files'})
        self.assertEqual(rows[1]['album'], 'Rivages')
        self.assertEqual(rows[1]['durationMs'], 123500)
        self.assertEqual(rows[1]['codec'], 'Opus')
        self.assertEqual({v['id'] for v in rows[1]['files']}, {self.master,self.a})
        self.assertEqual(rows[1], rows[3])
        self.assertNotIn('one.opus', response.get_data(as_text=True))

    def test_limits(self):
        self.assertEqual(len(self.post([self.a]*500).json), 500)
        for bad in ([], [self.b]*501, self.a, [1], [self.a, 'g'*32], ['a'*31], [self.a+'\n']):
            self.assertEqual(self.post(bad).status_code, 409)

    def test_no_partial_or_fallback(self):
        self.assertEqual(self.post([self.b, '0'*32, self.a]).status_code, 409)
        path = pipeline.LIBRARY/'one.opus'
        path.write_bytes(b'changed')
        self.assertEqual(self.post([self.b, self.a]).status_code, 409)
        path.unlink()
        self.assertEqual(self.post([self.a, self.b]).status_code, 409)

    def test_scope_and_family(self):
        self.scope['allowedFileIds'] = [self.a]
        self.assertEqual(self.post([self.a]).json[0]['files'], [])
        response = self.post([self.a, self.master, self.a])
        self.assertEqual(response.status_code, 409)
        self.assertNotIn(self.master, response.get_data(as_text=True))
        self.scope.update(family=True, familyApproved={self.a:self.index[self.a]['stamp']})
        self.index[self.a]['explicit'] = True
        self.assertEqual(self.post([self.a]).status_code, 409)
        self.scope = None
        self.assertEqual(self.post([self.b]).status_code, 403)

    def test_reordered_or_truncated_response(self):
        reload_queue = queue_resume._reload
        def changed(body):
            data = reload_queue(body).get_json()
            data['queue'] = change(data['queue'])
            return jsonify(data)
        with patch.object(queue_resume, '_reload', side_effect=changed):
            for change in (lambda rows: rows[::-1], lambda rows: rows[:-1]):
                self.assertEqual(self.post([self.a, self.a]).status_code, 409)
