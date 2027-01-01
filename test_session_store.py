"""Offline playback persistence tests using disposable local accounts."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

import accounts
import pipeline
import session_store as store

ADMIN = 'local-admin'
A, B = 'a' * 32, 'B' * 32
PASSWORD = 'synthetic account password'


class PlaybackStore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(pipeline, 'STATE', Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        accounts.init(PASSWORD)
        with accounts._db(True) as db:
            self.uid = accounts._create(db, 'demo', 'user', password='synthetic')

    def test_restart_isolation_and_clear(self):
        store.clear(ADMIN)
        self.assertIsNone(store.read(ADMIN))
        files = [A, B] * 250
        store.save(ADMIN, files, 499, 123456)
        store.save(self.uid, [B], 0, 0)
        accounts.init(PASSWORD)
        self.assertEqual(accounts._path().stat().st_mode & 0o777, 0o600)
        self.assertEqual(store.read(ADMIN), dict(files=files, index=499, position=123456))
        store.clear(ADMIN)
        store.clear(ADMIN)
        self.assertIsNone(store.read(ADMIN))
        self.assertEqual(store.read(self.uid), dict(files=[B], index=0, position=0))

    def test_validation(self):
        store.save(ADMIN, [A], 0, 1)
        for files in ([], [A]*501, A, None, [None], [A+'\n'], ['x'*32], ['../demo'], [A[:31]]):
            self.assertRaises(ValueError, store.save, ADMIN, files, 0, 0)
        for i, ms in ((-1, 0), (1, 0), (False, 0), (0, True), (0, -1), (0, 1.5), (0, 2**53)):
            self.assertRaises(ValueError, store.save, ADMIN, [B], i, ms)
        self.assertEqual(store.read(ADMIN)['files'], [A])
        with accounts._db(True) as db:
            db.execute("UPDATE playback_queue SET files='not json'")
        self.assertIsNone(store.read(ADMIN))

    def test_owner_only_and_deletion(self):
        store.save(self.uid, [A], 0, 5)
        with Flask(__name__).test_request_context():
            self.assertIsNone(store.read(self.uid))
            with patch.object(accounts, '_user', return_value={'id': ADMIN}):
                self.assertIsNone(store.read(self.uid))
                self.assertRaises(PermissionError, store.save, self.uid, [B], 0, 0)
                store.clear(self.uid)
                store.save(ADMIN, [A], 0, 1)
                self.assertEqual(store.read(ADMIN)['position'], 1)
        self.assertEqual(store.read(self.uid)['position'], 5)
        with accounts._db(True) as db:
            db.execute('UPDATE users SET enabled=0 WHERE id=?', (self.uid,))
        self.assertIsNone(store.read(self.uid))
        self.assertRaises(PermissionError, store.save, self.uid, [B], 0, 0)
        with accounts._db(True) as db:
            db.execute('DELETE FROM users WHERE id=?', (self.uid,))
            self.assertIsNone(db.execute('SELECT 1 FROM playback_queue WHERE uid=?', (self.uid,)).fetchone())
        store.clear(self.uid)
        self.assertRaises(PermissionError, store.save, self.uid, [B], 0, 0)
        self.assertEqual(store.read(ADMIN)['position'], 1)

    def test_atomic_updates(self):
        def write(n):
            store.save(self.uid, [A if n % 2 else B], 0, n)
            row = store.read(self.uid)
            self.assertEqual(row['files'], [A if row['position'] % 2 else B])
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(write, range(24)))


if __name__ == '__main__':
    unittest.main()
