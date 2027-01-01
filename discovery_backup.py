"""Create consistent private copies in a caller-owned, unpublished backup staging area."""
from contextlib import closing
from pathlib import Path
import sqlite3

FILES = ('listens.sqlite','shared-playlists.sqlite')


def source_uri(path, *, offline):
    # A read-only connection can still create -wal and -shm on a closed WAL
    # database. Only a stopped installation with no pending journal may skip
    # SQLite's locking and recovery. Never ignore committed WAL transactions.
    uri = path.resolve().as_uri()+'?mode=ro'
    if offline and not any(path.with_name(path.name+suffix).exists()
                           for suffix in ('-wal','-journal')):
        uri += '&immutable=1'
    return uri


def snapshot(state,stage, *, offline=False):
    """Call under the backup coordinator's write barrier. Never modify originals.

    stage must be a fresh private directory outside the live state. Discard the
    entire stage on any failure. Missing optional databases produce no file.
    """
    state,stage = Path(state),Path(stage)
    if (not stage.is_dir() or stage.is_symlink() or state.is_symlink() or not state.is_dir()
            or stage.resolve().is_relative_to(state.resolve())):
        raise ValueError('Répertoire de sauvegarde privée invalide')
    copied = []
    for name in FILES:
        src = state/name
        if src.is_symlink() or (src.exists() and not src.is_file()):
            raise ValueError('Source SQLite invalide')
        if not src.exists():
            continue
        dest = stage/name
        dest.touch(mode=0o600,exist_ok=False)
        with closing(sqlite3.connect(source_uri(src,offline=offline),uri=True)) as live, \
                closing(sqlite3.connect(dest)) as copy:
            live.backup(copy)
            copy.execute('PRAGMA journal_mode=DELETE')
            copy.execute('PRAGMA trusted_schema=OFF')
            copy.execute('PRAGMA secure_delete=ON')
            with copy:
                if name=='listens.sqlite':
                    copy.execute('DELETE FROM consent')
                    copy.execute('DELETE FROM outbox')
                    copy.execute('DROP TABLE IF EXISTS live_listens')
                else:
                    copy.execute("DELETE FROM members WHERE role<>'owner'")
                    copy.execute('UPDATE songs SET approved=0 WHERE list IN (SELECT id FROM lists WHERE family=1)')
                    copy.execute('UPDATE lists SET revision=revision+1')
            if copy.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:
                raise ValueError('Copie SQLite invalide')
        copied.append(name)
    return copied
