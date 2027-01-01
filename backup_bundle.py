"""Offline, encrypted SupraBox directory bundles. Trusted local operator only.
Keep the Fernet key separately. Application and external writers must be stopped.
"""
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import sqlite3
import stat
import struct
import tempfile
import time

from cryptography.fernet import Fernet, InvalidToken
from discovery_backup import snapshot, source_uri

VERSION = 1
BLOCK = 4 * 1024**2
MARGIN = 64 * 1024**2
MEDIA = {'archive', 'library', 'inbox', 'export'}
OMIT = {'integration-grants.json', 'connections.key', 'jelly-link.key', 'worker.lock', 'task-schedule.lock'}
MANIFEST_LIMIT = 128 * 1024**2


def require(condition):
    if not condition:
        raise ValueError('Sauvegarde ou emplacement invalide.')


def directory(path):
    path = Path(path).absolute()
    require(path.is_dir() and path.resolve(strict=True) == path)
    if not os.access(path, os.R_OK | os.X_OK):
        raise PermissionError('Lecture impossible.')
    return path


def capacity(path, need):
    if not os.access(path, os.W_OK | os.X_OK):
        raise PermissionError('Écriture impossible.')
    free = shutil.disk_usage(path).free
    return dict(available=free, required=need+MARGIN, missing=max(0, need+MARGIN-free))


def disjoint(paths):
    for i, p in enumerate(paths):
        for other in paths[:i]:
            require(not (p == other or p in other.parents or other in p.parents))


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        try:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
            sync_dir(path.parent)
        finally:
            Path(out.name).unlink(missing_ok=True)


@contextmanager
def _offline(state):
    # Same lock as server.init(), held across all DB snapshots and file reads.
    fd = os.open(state/'worker.lock', os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        require(stat.S_ISREG(os.fstat(fd).st_mode))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        from task_schedule import Scheduler
        with Scheduler(state, {}, None)._locked():
            yield
    finally:
        os.close(fd)


def _stamp(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _scan(roots):
    entries = {}
    def visit(path, name):
        info = path.lstat()
        require(stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
        folder = stat.S_ISDIR(info.st_mode)
        if not os.access(path, os.R_OK | (os.X_OK if folder else 0)):
            raise PermissionError('Source inaccessible.')
        entries[name] = (folder, _stamp(info))
        if folder:
            for child in sorted(path.iterdir()):
                if name == 'state' and child.name in OMIT:
                    continue
                require('\\' not in child.name)
                visit(child, name+'/'+child.name)
    for name, root in roots.items():
        visit(root, name)
    return entries


def _plan(state, media, dest, include_media):
    require(type(include_media) is bool and set(media) <= MEDIA)
    if include_media:
        require({'archive', 'library'} <= set(media))
    roots = {'state':directory(state), **{k:directory(v) for k,v in media.items()}}
    dest = Path(dest).absolute()
    parent = directory(dest.parent)
    require(not os.path.lexists(dest))
    import split_storage
    if 'SUPRABOX_BULK_DIR' in os.environ:
        roots['bulk'] = directory(Path(os.environ['SUPRABOX_BULK_DIR']))
    split_storage.validate(roots['state'], roots.get('bulk',roots['state']))
    disjoint([*roots.values(), dest])
    entries = _scan(roots)
    require('state/accounts.sqlite3' in entries)
    volumes = {}
    for name in roots:
        sizes = [stamp[2] for path,(folder,stamp) in entries.items()
                 if path.startswith(name+'/') and not folder]
        volumes[name] = dict(files=len(sizes), bytes=sum(sizes), included=name in ('state','bulk') or include_media)
    raw = sum(v['bytes'] for v in volumes.values() if v['included'])
    estimate = (raw*4+2)//3 + volumes['state']['bytes'] + sum(4096+len(k.encode())*2 for k in entries)
    report = dict(version=VERSION, volumes=volumes, space=capacity(parent, estimate))
    return roots, entries, dest, report


def preview(state, media, dest, *, include_media=False):
    """Estimate capacity without acquiring write locks or creating the bundle."""
    return _plan(state, media, dest, include_media)[3]


def _database(path):
    with path.open('rb') as f:
        header = f.read(16)
    if header == b'SQLite format 3\0':
        return True
    require(path.suffix.lower() not in ('.sqlite', '.sqlite3', '.db') or not header)
    return False


def check_db(db, accounts=False):
    require(db.execute('PRAGMA integrity_check').fetchall() == [('ok',)])
    if accounts:
        require(db.execute('SELECT count(*) FROM sessions').fetchone()[0] == 0)
        require(db.execute("SELECT 1 FROM users WHERE enabled=1 AND role='admin' AND password IS NOT NULL").fetchone())


def _snapshot(path, copy, accounts):
    with closing(sqlite3.connect(source_uri(path,offline=True), uri=True)) as src, \
            closing(sqlite3.connect(copy)) as db:
        src.backup(db)
        db.execute('PRAGMA journal_mode=DELETE')
        if accounts:
            db.execute('PRAGMA secure_delete=ON')
            with db:
                db.execute('DELETE FROM sessions')
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='jelly_links'").fetchone():
                    db.execute('DELETE FROM jelly_links')
            db.execute('VACUUM')
        check_db(db, accounts)


def _pack(path, output, cipher):
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as src:
        while block := src.read(BLOCK):
            digest.update(block)
            size += len(block)
            token = cipher.encrypt(block)
            output.write(struct.pack('>I', len(token)))
            output.write(token)
    return dict(size=size, sha256=digest.hexdigest())


def create(state, media, dest, key, *, include_media=False):
    """No overwrite. Destination parent must be private and operator-controlled."""
    cipher = Fernet(key)
    state = directory(state)
    with _offline(state):
        roots, entries, dest, report = _plan(state, media, dest, include_media)
        if report['space']['missing']:
            raise OSError('Espace insuffisant pour la sauvegarde.')
        rows = []
        databases = {name for name,(folder,_) in entries.items()
                     if not folder and name.startswith('state/') and _database(state/name[6:])}
        require('state/accounts.sqlite3' in databases)
        sidecars = {name+suffix for name in databases for suffix in ('-wal','-shm','-journal')}
        with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
            stage = Path(tmp)/'bundle'
            stage.mkdir(mode=0o700)
            private = Path(tmp)/'private'
            private.mkdir(mode=0o700)
            sanitized = snapshot(state,private,offline=True)
            with (stage/'payload').open('xb') as out:
                os.fchmod(out.fileno(), 0o600)
                for name,(folder,stamp) in entries.items():
                    root, _, rel = name.partition('/')
                    if not report['volumes'][root]['included'] or name in sidecars:
                        continue
                    row = dict(path=name, directory=folder, mtime=stamp[3])
                    rows.append(row)
                    if folder:
                        continue
                    source = roots[root]/rel
                    require(_stamp(source.lstat()) == stamp)
                    if root=='state' and rel in sanitized:
                        row.update(_pack(private/rel, out, cipher), database=True)
                    elif name in databases:
                        copy = Path(tmp)/'snapshot'
                        _snapshot(source, copy, name=='state/accounts.sqlite3')
                        row.update(_pack(copy, out, cipher), database=True)
                        copy.unlink()
                    else:
                        row.update(_pack(source, out, cipher))
                out.flush()
                os.fsync(out.fileno())
            # SQLite readers can change shared-memory locks, never committed WAL content.
            def stable(items):
                return {k:v for k,v in items.items() if not (k in sidecars and k.endswith('-shm'))}
            require(stable(entries) == stable(_scan(roots)))
            # Source totals include SQLite journals. Report what will actually
            # be restored separately, after snapshotting and sanitization.
            for volume in report['volumes'].values():
                volume.update(savedFiles=0, savedBytes=0, databases=0)
            for row in rows:
                if not row['directory']:
                    volume = report['volumes'][row['path'].split('/',1)[0]]
                    volume['savedFiles'] += 1
                    volume['savedBytes'] += row['size']
                    volume['databases'] += int(row.get('database',False))
            manifest = dict(version=VERSION, id=secrets.token_hex(16), created=int(time.time()),
                            volumes=report['volumes'], entries=rows)
            sealed = cipher.encrypt(json.dumps(manifest, separators=(',', ':')).encode())
            require(len(sealed) <= MANIFEST_LIMIT)
            atomic(stage/'manifest', sealed)
            inspect(stage, key)
            require(not os.path.lexists(dest))
            stage.rename(dest)
            sync_dir(dest.parent)
            return {k:v for k,v in manifest.items() if k != 'entries'}


def _decrypt(cipher, token):
    try:
        return cipher.decrypt(token)
    except InvalidToken:
        raise ValueError('Clé incorrecte ou sauvegarde altérée.') from None


def manifest(bundle, key):
    bundle = directory(bundle)
    require({p.name for p in bundle.iterdir()} == {'manifest','payload'})
    for path in bundle.iterdir():
        require(stat.S_ISREG(path.lstat().st_mode))
    require((bundle/'manifest').stat().st_size <= MANIFEST_LIMIT)
    doc = json.loads(_decrypt(Fernet(key), (bundle/'manifest').read_bytes()))
    require(doc['version'] == VERSION and len(doc['id']) == 32
            and all(c in '0123456789abcdef' for c in doc['id']))
    roots = {name for name,v in doc['volumes'].items() if v['included'] is True}
    require('state' in roots and roots <= MEDIA | {'state','bulk'})
    omitted = {'state/'+item for item in OMIT}
    seen, folders = set(), set()
    for row in doc['entries']:
        name = row['path']
        path = PurePosixPath(name)
        require(name not in omitted)
        require(name and name != '.' and not path.is_absolute() and '..' not in path.parts
                and str(path) == name and '\\' not in name and '\0' not in name and name not in seen
                and (name in roots or str(path.parent) in folders))
        require(type(row['directory']) is bool and type(row['mtime']) is int)
        seen.add(name)
        if row['directory']:
            folders.add(name)
        else:
            require(type(row['size']) is int and row['size'] >= 0 and len(row['sha256']) == 64)
    require(roots <= folders and 'state/accounts.sqlite3' in seen - folders)
    return doc


def unpack(stream, cipher, row, output=None):
    digest = hashlib.sha256()
    left = row['size']
    while left:
        header = stream.read(4)
        require(len(header) == 4)
        length, = struct.unpack('>I', header)
        require(0 < length <= 2*BLOCK)
        token = stream.read(length)
        require(len(token) == length)
        block = _decrypt(cipher, token)
        require(len(block) == min(left, BLOCK))
        if output is not None:
            output.write(block)
        digest.update(block)
        left -= len(block)
    require(digest.hexdigest() == row['sha256'])


def inspect(bundle, key):
    bundle = directory(bundle)
    doc = manifest(bundle, key)
    cipher = Fernet(key)
    with (bundle/'payload').open('rb') as stream:
        for row in doc['entries']:
            if not row['directory']:
                unpack(stream, cipher, row)
        require(not stream.read(1))
    return {k:v for k,v in doc.items() if k != 'entries'}
