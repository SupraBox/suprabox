"""Read local references without returning owners, titles or private content."""
from contextlib import contextmanager, ExitStack, closing
import json
import re
import sqlite3

import pipeline as m


def _ids(value):
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _ids(k)
            yield from _ids(v)
    elif isinstance(value, list):
        for v in value:
            yield from _ids(v)
    elif isinstance(value, str) and re.fullmatch('[a-f0-9]{32}',value):
        yield value


@contextmanager
def protected(*, lock=False):
    """Freeze existing stores only during the short commit phase, not encoding."""
    refs=set()
    with ExitStack() as stack:
        for folder, tables in [('playlists',('drafts','notes')),('queue-resume',('checkpoints',))]:
            path=m.STATE/folder/'private.sqlite'
            m.require(path.resolve()==path and not path.is_symlink(),'Stockage privé lié')
            if not path.exists():
                continue
            mode='rw' if lock else 'ro'
            db=stack.enter_context(closing(sqlite3.connect(path.as_uri()+'?mode='+mode,uri=True,timeout=1)))
            db.execute('BEGIN IMMEDIATE' if lock else 'BEGIN')
            for table in tables:
                if table=='notes':
                    refs.update(row[0] for row in db.execute('SELECT id FROM notes'))
                else:
                    for body, in db.execute('SELECT body FROM '+table+' WHERE body IS NOT NULL'):
                        refs.update(_ids(json.loads(body)))
        yield refs
