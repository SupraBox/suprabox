from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import pipeline
import listen_history
import shared_playlists
import discovery_backup as backup


class Backup(unittest.TestCase):
    def test_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            state,stage = Path(tmp)/'state',Path(tmp)/'stage'
            state.mkdir()
            stage.mkdir()
            self.assertEqual(backup.snapshot(state,stage),[])
            with patch.object(pipeline,'STATE',state):
                with listen_history.database() as db:
                    db.execute("INSERT INTO consent VALUES ('a','jellyfin','profile')")
                    db.execute("INSERT INTO outbox VALUES ('a','1','jellyfin','profile','pending')")
                    db.execute("INSERT INTO listens VALUES ('a','1','song','stamp',5,10,'skip',0,1)")
                with shared_playlists.database() as db:
                    db.execute("INSERT INTO lists VALUES ('x','a','Demo',1,5)")
                    db.execute("INSERT INTO songs VALUES ('x','file','stamp',1)")
                    db.executemany("INSERT INTO members VALUES ('x',?,?,1)",[('a','owner'),('b','editor')])
            self.assertEqual(backup.snapshot(state,stage),list(backup.FILES))
            for folder,live in ((state,True),(stage,False)):
                with closing(sqlite3.connect(folder/'listens.sqlite')) as db:
                    for table in ('consent','outbox'):
                        self.assertEqual(db.execute('SELECT count(*) FROM '+table).fetchone()[0],int(live))
                    self.assertEqual(db.execute('SELECT owner FROM listens').fetchall(),[('a',)])
                with closing(sqlite3.connect(folder/'shared-playlists.sqlite')) as db:
                    self.assertEqual(db.execute('SELECT approved FROM songs').fetchone()[0],int(live))
                    self.assertEqual(db.execute('SELECT count(*) FROM members').fetchone()[0],1+int(live))
                    self.assertEqual(db.execute('SELECT revision FROM lists').fetchone()[0],5 if live else 6)
            with self.assertRaises(FileExistsError):
                backup.snapshot(state,stage)
            with self.assertRaises(ValueError):
                backup.snapshot(state,state)


if __name__=='__main__':
    unittest.main()
