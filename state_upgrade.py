"""One-time SQLite snapshots before local accounts take ownership of 0.7 data."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile


def snapshot(state):
    target = state/'before-0.8.3'
    if target.exists():
        if target.is_symlink() or not (target/'complete').is_file():
            raise RuntimeError('Sauvegarde avant migration incomplète')
        return
    sources = [state/name for name in ('community.sqlite', 'queue.sqlite', 'playlists/private.sqlite')]
    if not any(path.exists() for path in sources):
        return
    with tempfile.TemporaryDirectory(dir=state) as work:
        stage = Path(work)/'backup'
        stage.mkdir(mode=0o700)
        for src in sources:
            if not src.exists():
                continue
            if src.is_symlink() or src.parent.is_symlink() or not src.is_file():
                raise RuntimeError('Chemin de base de données non pris en charge')
            dest = stage/src.relative_to(state)
            dest.parent.mkdir(exist_ok=True, mode=0o700)
            with closing(sqlite3.connect(src.resolve().as_uri()+'?mode=ro', uri=True)) as db, closing(sqlite3.connect(dest)) as copy:
                db.backup(copy)
                if copy.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise RuntimeError('Sauvegarde SQLite invalide')
            dest.chmod(0o600)
        (stage/'complete').touch(mode=0o600)
        stage.rename(target)
