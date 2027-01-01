"""Restore only inside a dedicated, private, offline workspace.

A generation is selected by a local marker, never by replacing live mounts.
Consumers must stop all writers before changing the selection.
"""
from contextlib import contextmanager, closing, ExitStack
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

from cryptography.fernet import Fernet

import backup_bundle as bundle

INDEX = '.suprabox-recovery'


def _index(root):
    marker = root/INDEX
    if not marker.exists():
        bundle.require(not any(root.iterdir()))
        return dict(version=1, active=None, previous=None, pending=None, generations=[])
    bundle.require(stat.S_ISREG(marker.lstat().st_mode))
    index = json.loads(marker.read_text())
    known = index['generations']
    bundle.require(index['version'] == 1 and isinstance(known, list))
    for name in known:
        bundle.require(re.fullmatch('[a-f0-9]{32}', name))
    for label in ('active','previous','pending'):
        bundle.require(index[label] is None or index[label] in known)
    for path in root.iterdir():
        if path.name == '.partial' and index['pending']:
            bundle.require(stat.S_ISREG(path.lstat().st_mode))
        elif path != marker:
            bundle.require(path.name in known and stat.S_ISDIR(path.lstat().st_mode))
    return index


def _save(root, index):
    bundle.atomic(root/INDEX, json.dumps(index).encode())


@contextmanager
def _exclusive(root):
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with ExitStack() as locks:
            index = _index(root)
            for name in index['generations']:
                state = root/name/'state'
                lock = state/'worker.lock'
                if lock.exists():
                    bundle.directory(state)
                    locks.enter_context(bundle._offline(state))
            yield
    finally:
        os.close(fd)


def _workspace(path):
    root = bundle.directory(path)
    bundle.require(root.stat().st_uid == os.geteuid() and not root.stat().st_mode & 0o077)
    return root


def current(target):
    root = _workspace(target)
    active = _index(root)['active']
    return bundle.directory(root/active) if active else None


def _verified(path, row):
    info = path.lstat()
    bundle.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size == row['size'])
    with path.open('rb') as src:
        digest = hashlib.file_digest(src, 'sha256').hexdigest()
    bundle.require(digest == row['sha256'])
    if row.get('database') or row['path'] == 'state/accounts.sqlite3':
        with closing(sqlite3.connect(path.as_uri()+'?immutable=1', uri=True)) as db:
            bundle.check_db(db, row['path'] == 'state/accounts.sqlite3')


def _existing(stage, entries):
    found = set()
    rows = {r['path']:r for r in entries}
    def visit(folder):
        for path in folder.iterdir():
            name = path.relative_to(stage).as_posix()
            bundle.require(name in rows)
            row = rows[name]
            if row['directory']:
                bundle.require(stat.S_ISDIR(path.lstat().st_mode))
                visit(path)
            else:
                _verified(path, row)
            found.add(name)
    if stage.exists():
        bundle.directory(stage)
        visit(stage)
    return found


def _plan(source, key, root):
    bundle.disjoint([source, root])
    index = _index(root)
    doc = bundle.manifest(source, key)
    ident = doc['id']
    bundle.require(index['pending'] == ident or
                   (not index['pending'] and ident not in index['generations']))
    stage = root/ident
    found = _existing(stage, doc['entries'])
    required = sum(row.get('size', 0)+4096 for row in doc['entries'] if row['path'] not in found)
    return doc, index, found, bundle.capacity(root, required)


def preview(source, key, target):
    root = _workspace(target)
    source = bundle.directory(source)
    doc, _, found, space = _plan(source, key, root)
    report = bundle.inspect(source, key)
    bundle.require(report['id'] == doc['id'])
    return dict(report, space=space, alreadyVerified=len(found))


def restore(source, key, target, *, confirm_id, progress=None):
    """Resume verified files only. Activation is an atomic local pointer change."""
    root = _workspace(target)
    source = bundle.directory(source)
    with _exclusive(root):
        doc, index, found, space = _plan(source, key, root)
        ident = doc['id']
        bundle.require(confirm_id == ident)
        if space['missing']:
            raise OSError('Espace insuffisant pour la restauration.')
        cipher = Fernet(key)
        stage = root/ident
        if not index['pending']:
            index['pending'] = ident
            index['generations'].append(ident)
            _save(root, index)
        stage.mkdir(mode=0o700, exist_ok=True)
        # A fixed scratch file outside all restored trees can survive a hard stop.
        scratch = root/'.partial'
        scratch.unlink(missing_ok=True)
        with (source/'payload').open('rb') as stream:
            for i, row in enumerate(doc['entries']):
                path = stage/row['path']
                if row['directory']:
                    path.mkdir(mode=0o700, exist_ok=True)
                elif row['path'] in found:
                    bundle.unpack(stream, cipher, row)
                else:
                    try:
                        fd = os.open(scratch, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                        with os.fdopen(fd, 'wb') as out:
                            bundle.unpack(stream, cipher, row, out)
                            out.flush()
                            os.fsync(out.fileno())
                        _verified(scratch, row)
                        os.utime(scratch, ns=(row['mtime'], row['mtime']))
                        bundle.require(not os.path.lexists(path))
                        scratch.rename(path)
                        bundle.sync_dir(path.parent)
                    finally:
                        scratch.unlink(missing_ok=True)
                if progress:
                    progress(i+1, len(doc['entries']))
            bundle.require(not stream.read(1))
        bundle.require(len(_existing(stage, doc['entries'])) == len(doc['entries']))
        for row in reversed(doc['entries']):
            if row['directory']:
                bundle.sync_dir(stage/row['path'])
        bundle.sync_dir(stage)
        index.update(previous=index['active'], active=ident, pending=None)
        _save(root, index)
        return stage


def abandon(target, *, confirm_id):
    """Detach a failed staging tree. Never delete or select its contents."""
    root = _workspace(target)
    with _exclusive(root):
        index = _index(root)
        bundle.require(confirm_id and confirm_id == index['pending'])
        (root/'.partial').unlink(missing_ok=True)
        index.update(pending=None)
        _save(root, index)
        return current(root)


def rollback(target, *, confirm_id):
    """Re-select the preceding offline generation, retaining both for inspection."""
    root = _workspace(target)
    with _exclusive(root):
        index = _index(root)
        bundle.require(confirm_id and confirm_id == index['active'] and not index['pending'])
        if index['previous']:
            bundle.directory(root/index['previous'])
        index.update(active=index['previous'], previous=None)
        _save(root, index)
        return current(root)
