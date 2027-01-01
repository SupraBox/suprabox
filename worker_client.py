"""Synchronous Core side of the optional local, shared-filesystem queue."""
import fcntl
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
import uuid

_LIMIT = 1024 * 1024
_POLL = .1
_TIMEOUT = 1260  # Worker execution is capped at 1200 s.
_ORPHAN_AGE = 86400
_OPERATIONS = {'probe', 'encode', 'gain', 'extract'}


class WorkerError(RuntimeError):
    """Safe for display. Never forward a worker traceback or local path."""


def enabled():
    return bool(os.environ.get('SUPRABOX_JOBS_DIR'))


def _check(condition):
    if not condition:
        raise WorkerError('Données de traitement invalides.')


def _values(value, depth=0):
    _check(depth <= 20)
    if isinstance(value, dict):
        for key, item in value.items():
            _check(isinstance(key, str))
            _values(key, depth+1)
            _values(item, depth+1)
    elif isinstance(value, list):
        for item in value:
            _values(item, depth+1)
    elif isinstance(value, str):
        _check(not value.startswith(('/', '~/', '\\')) and '\x00' not in value
               and not re.match(r'^[a-zA-Z]:[\\/]', value) and '..' not in re.split(r'[\\/]', value))
    elif isinstance(value, float):
        _check(math.isfinite(value))
    else:
        _check(value is None or type(value) in (int, bool))


def _open(name, parent=None, directory=False):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags | (os.O_DIRECTORY if directory else 0), dir_fd=parent)
    info = os.fstat(fd)
    if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1):
        os.close(fd)
        raise WorkerError('Fichier de traitement invalide.')
    return fd


def _stamp(stream):
    s = os.fstat(stream.fileno())
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _copy(stream, target):
    before = _stamp(stream)
    with target.open('xb') as dst:
        shutil.copyfileobj(stream, dst, 1024 * 1024)
        _check(dst.tell() == before[2] and before == _stamp(stream))


def _outputs(parent, target, remaining, depth=0):
    # All worker-controlled components are opened relative to pinned directories.
    _check(depth <= 32)
    with os.scandir(parent) as entries:
        for entry in entries:
            remaining[0] -= 1
            _check(remaining[0] >= 0 and '\\' not in entry.name)
            dest = target / entry.name
            if entry.is_dir(follow_symlinks=False):
                child = _open(entry.name, parent, True)
                try:
                    dest.mkdir()
                    _outputs(child, dest, remaining, depth+1)
                finally:
                    os.close(child)
            else:
                with os.fdopen(_open(entry.name, parent), 'rb') as src:
                    remaining[1] -= _stamp(src)[2]
                    _check(remaining[1] >= 0)
                    _copy(src, dest)


def _unique(items):
    result = dict(items)
    _check(len(result) == len(items))
    return result


def _wait(fd, deadline):
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise WorkerError('Délai du worker dépassé.')
        try:
            response = _open('result.json', fd)
        except FileNotFoundError:
            time.sleep(min(left, _POLL))
            continue
        with os.fdopen(response, 'rb') as src:
            raw = src.read(_LIMIT+1)
        _check(len(raw) <= _LIMIT)
        data = json.loads(raw.decode('utf-8'), object_pairs_hook=_unique)
        _check(isinstance(data, dict))
        if data.get('ok') is False and isinstance(data.get('error'), str):
            raise WorkerError('Échec du traitement par le worker.')
        _check(set(data) == {'ok','result'} and data['ok'] is True and isinstance(data['result'], dict))
        _values(data['result'])
        return data['result']


def _reap(root):
    # Only collect our own abandoned requests. An active caller holds a lease
    # throughout the copy, the wait and the export, including long extractions.
    with os.scandir(root) as entries:
        for entry in entries:
            if not re.fullmatch('[0-9a-f]{32}', entry.name) or not entry.is_dir(follow_symlinks=False):
                continue
            try:
                with os.fdopen(_open(Path(entry.path)/'.core'), 'rb') as lease:
                    fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    if os.fstat(lease.fileno()).st_mtime < time.time()-_ORPHAN_AGE:
                        shutil.rmtree(entry.path)
            except (OSError, WorkerError):
                continue


def _submit(operation, source, destination, options):
    if not enabled():
        raise WorkerError('File de traitement désactivée.')
    _check(operation in _OPERATIONS and isinstance(options, dict))
    root = Path(os.environ['SUPRABOX_JOBS_DIR'])
    _check(root.is_absolute() and root != Path('/') and root.resolve() == root and root.is_dir())
    _check(destination.is_dir() and not destination.is_symlink() and not any(destination.iterdir()))
    _check(not destination.resolve().is_relative_to(root))
    _values(options)
    suffix = source.suffix.lower()
    _check(re.fullmatch(r'\.[a-z0-9]{1,10}', suffix))
    name = 'input' + suffix
    _check(operation != 'extract' or suffix == '.zip')
    payload = json.dumps(dict(operation=operation, options=options, source=name)).encode()
    _check(len(payload) <= 16384)
    _reap(root)
    job = root / uuid.uuid4().hex
    job.mkdir(mode=0o770)
    try:
        with (job/'.core').open('xb') as lease:
            fcntl.flock(lease, fcntl.LOCK_EX)
            with os.fdopen(_open(source), 'rb') as src:
                identity = _stamp(src)
                _check(0 < identity[2] <= 12*1024**3)
                _copy(src, job/name)
            fd = _open(job, directory=True)
            try:
                with (job/'.request.tmp').open('xb') as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                (job/'.request.tmp').replace(job/'request.json')
                result = _wait(fd, time.monotonic()+_TIMEOUT)
                with os.fdopen(_open(source), 'rb') as src:
                    _check(_stamp(src) == identity)
                out = _open('out', fd, True)
                try:
                    if operation == 'probe':
                        with os.scandir(out) as entries:
                            _check(next(entries, None) is None)
                        return result
                    # Preserve the caller's empty destination on every failure.
                    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
                        stage = Path(tmp)/'out'
                        stage.mkdir()
                        _outputs(out, stage, [50000, 24*1024**3])
                        _check(any(stage.iterdir()))
                        if operation == 'extract':
                            names = result.get('files')
                            _check(isinstance(names, list) and all(isinstance(n, str) for n in names))
                            actual = {p.relative_to(stage).as_posix() for p in stage.rglob('*') if p.is_file()}
                            _check(actual and len(actual) == len(names) and actual == set(names))
                        else:
                            codec = result.get('codec')
                            _check(codec in ('flac','opus','mp3'))
                            name = ('audio.' if operation == 'encode' else 'gain.') + codec
                            output = stage/name
                            _check(result.get('file') == name and list(stage.iterdir()) == [output]
                                   and output.is_file() and type(result.get('bytes')) is int
                                   and output.stat().st_size == result['bytes'] > 0)
                        stage.replace(destination)
                finally:
                    os.close(out)
                return result
            finally:
                os.close(fd)
    finally:
        if job.exists():
            shutil.rmtree(job)


def submit(operation, source, destination, options):
    """Publish once. A failed call is never replayed or run locally."""
    try:
        return _submit(operation, Path(source), Path(destination), options)
    except (OSError, ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise WorkerError('File de traitement indisponible ou réponse invalide.') from exc
