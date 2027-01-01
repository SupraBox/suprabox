import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock

from task_schedule import Operation, Scheduler


class Schedule(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = sqlite3.connect(self.root/'accounts.sqlite3')
        self.addCleanup(self.db.close)
        self.db.executescript("""CREATE TABLE users(id,role,enabled);
            INSERT INTO users VALUES ('a','admin',1),('b','user',1);""")
        self.gate = threading.Lock()
        self.preview, self.apply = Mock(), Mock()
        self.registry = {'maintenance':Operation(self.preview, self.apply)}
        self.s = self.restart()

    def restart(self):
        return Scheduler(self.root, self.registry, self.gate, clock=lambda: 1000)

    def configure(self, **kw):
        return self.s.configure('a','maintenance',60,100,**kw)

    def test_feature_suspension(self):
        self.configure(enabled=True)
        self.assertIsNone(self.s.tick(lambda name: False))
        self.preview.assert_not_called()
        self.assertEqual(self.restart().tick(lambda name: True)['next'],1060)
        self.preview.assert_called_once()

    def test_default_and_restart(self):
        self.configure()
        self.assertIsNone(self.s.tick())
        self.configure(enabled=True)
        self.assertEqual(self.restart().tick()['next'],1060)
        self.assertIsNone(self.s.tick())
        self.preview.assert_called_once()
        self.apply.assert_not_called()

    def test_authorization_and_lock(self):
        with self.assertRaises(PermissionError):
            self.s.configure('b','maintenance',60,100)
        with self.assertRaises(ValueError):
            self.configure(enabled=True,apply=True)
        self.configure(enabled=True,apply=True,confirm=True)
        with self.gate:
            self.assertIsNone(self.s.tick())
        with self.s._locked(), self.assertRaises(BlockingIOError):
            self.restart().tick()
        self.s.tick()
        self.apply.assert_called_once()
        self.configure(enabled=True)
        with self.db:
            self.db.execute('UPDATE users SET enabled=0')
        self.assertEqual(self.s.tick()['status'],'blocked')
        self.preview.assert_not_called()

    def test_interruption(self):
        self.configure(enabled=True)
        self.preview.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.s.tick()
        self.assertIsNone(self.restart().tick())
        self.assertEqual(self.s.list('a')['maintenance']['status'],'interrupted')
        self.configure(enabled=True)
        self.preview.side_effect = ValueError('sensitive-fixture')
        self.assertEqual(self.s.tick()['status'],'error')
        self.assertNotIn('sensitive-fixture', self.s.path.read_text())
        self.assertIsNone(self.s.tick())


if __name__ == '__main__':
    unittest.main()
