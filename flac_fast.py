"""Fixed-size native FLAC metadata edits. Journal the original before writing.

The caller supplies SHA-256 hex of the raw prefix and of all remaining bytes.
Restoration trusts the journal's prefix length even if the current block chain
is unreadable. File locking is advisory, so serialize writers in the caller too.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import io
import os
from pathlib import Path
import stat


_MAX_HEADER = 128 * 1024 * 1024
_MAX_BLOCK = (1 << 24) - 1
_MAX_COUNT = 65536


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _blocks(src):
    _check(src.read(4) == b'fLaC', 'FLAC non standard')
    for index in range(_MAX_COUNT):
        head = src.read(4)
        _check(len(head) == 4, 'Bloc FLAC incomplet')
        kind = head[0] & 127
        size = int.from_bytes(head[1:], 'big')
        _check(kind != 127 and ((kind == 0) == (index == 0)), 'Bloc FLAC invalide')
        _check(kind != 0 or size == 34, 'STREAMINFO invalide')
        _check(src.tell() + size <= _MAX_HEADER, 'En-tête FLAC trop grand')
        data = src.read(size)
        _check(len(data) == size, 'Métadonnées FLAC tronquées')
        yield head + data
        if head[0] & 128:
            return
    raise ValueError('Trop de blocs FLAC')


def _metadata(header):
    _check(isinstance(header, bytes), 'En-tête binaire requis')
    src = io.BytesIO(header)
    blocks = [b for b in _blocks(src) if b[0] & 127 != 1]
    _check(src.tell() == len(header), 'Octets après le dernier bloc FLAC')
    return blocks


def fit_header(original: bytes, tagged: bytes) -> bytes | None:
    """Keep tagged blocks in order and pack zero padding at the end, or return None."""
    stream = _metadata(original)[0]
    blocks = _metadata(tagged)
    _check(stream[1:] == blocks[0][1:], 'STREAMINFO modifié')
    room = len(original) - 4 - sum(map(len, blocks))
    if room < 0 or 0 < room < 4:
        return None
    while room:
        # A second block needs its own four-byte descriptor.
        total = min(room, _MAX_BLOCK + 4)
        if 0 < room - total < 4:
            total = room - 4
        size = total - 4
        blocks.append(b'\x01' + size.to_bytes(3, 'big') + bytes(size))
        room -= total
    if len(blocks) > _MAX_COUNT:
        return None
    out = bytearray(b'fLaC')
    for i, block in enumerate(blocks):
        start = len(out)
        out.extend(block)
        out[start] = (block[0] & 127) | (128 if i == len(blocks)-1 else 0)
    return bytes(out)


def _stamp(path):
    info = path.lstat()
    _check(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and path.resolve() == path,
           'Fichier FLAC lié ou non régulier')
    return _identity(info)


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _verify(path, src, previous):
    _check(_stamp(path) == _identity(os.fstat(src.fileno())) == previous, 'Fichier FLAC modifié')


@contextmanager
def _open(path, write=False):
    path = Path(path).absolute()
    before = _stamp(path)
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR if write else os.O_RDONLY)
    with os.fdopen(os.open(path, flags), 'r+b' if write else 'rb') as src:
        lock = fcntl.LOCK_EX if write else fcntl.LOCK_SH
        fcntl.flock(src, lock | fcntl.LOCK_NB)
        _verify(path, src, before)
        yield path, src, before


def read_header(path) -> bytes:
    """Return fLaC and the complete metadata chain, excluding the audio frames."""
    with _open(path) as (path, src, before):
        header = b'fLaC' + b''.join(_blocks(src))
        _check(len(header) < before[2], 'Flux audio vide')
        _verify(path, src, before)
        return header


def _audio(src, offset):
    src.seek(offset)
    digest = hashlib.sha256()
    for chunk in iter(lambda: src.read(1024 * 1024), b''):
        digest.update(chunk)
    return digest.hexdigest()


def _replace(path, header, expected, audio_hash, before_write=None):
    stream = _metadata(header)[0]
    with _open(path, True) as (path, src, before):
        _check(len(header) < before[2], 'Flux audio vide')
        if expected is not None:
            blocks = _blocks(src)
            first = next(blocks)
            current = b'fLaC' + first + b''.join(blocks)
            _check(len(current) == len(header) and first[1:] == stream[1:],
                   'Taille ou STREAMINFO modifié')
            _check(hashlib.sha256(current).hexdigest() == expected, 'En-tête FLAC modifié')
        _check(_audio(src, len(header)) == audio_hash, 'Flux audio modifié')
        _verify(path, src, before)
        if before_write is not None:
            before_write()
            _verify(path, src, before)
        fd = src.fileno()
        view = memoryview(header)
        offset = 0
        while offset < len(view):
            count = os.pwrite(fd, view[offset:], offset)
            if not count:
                raise OSError('Écriture FLAC incomplète')
            offset += count
        os.fsync(fd)
        after = _identity(os.fstat(fd))
        _check(after[:3] == before[:3] and os.pread(fd, len(header), 0) == header,
               'Écriture FLAC non conforme')
        _check(_audio(src, len(header)) == audio_hash, 'Flux audio modifié pendant l’écriture')
        _verify(path, src, after)


def write_header(path, header: bytes, *, expected_header_hash: str, audio_hash: str, before_write=None):
    """Replace only a matching, intact prefix without moving the audio."""
    _check(isinstance(expected_header_hash, str), 'Empreinte de l’en-tête requise')
    _replace(path, header, expected_header_hash, audio_hash, before_write)


def restore_header(path, header: bytes, *, audio_hash: str):
    """Recover a damaged prefix using a trusted saved header and audio digest."""
    _replace(path, header, None, audio_hash)
