from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import state_upgrade

with TemporaryDirectory() as work:
    root = Path(work)
    (root/'playlists').mkdir()
    with closing(sqlite3.connect(root/'playlists/private.sqlite')) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('CREATE TABLE demo (a INTEGER)')
        db.execute('INSERT INTO demo VALUES(1)')
        db.commit()
        state_upgrade.snapshot(root)
        db.execute('DELETE FROM demo')
        db.commit()
        state_upgrade.snapshot(root)
    with closing(sqlite3.connect(root/'before-0.8.3/playlists/private.sqlite')) as copy:
        assert copy.execute('SELECT a FROM demo').fetchall()==[(1,)]
