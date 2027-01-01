"""Run inside the exact Ubuntu release image, offline and unprivileged."""
import sqlite3

with sqlite3.connect(':memory:') as db:
    assert not db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]
    assert 'fts5' not in {row[0] for row in db.execute('PRAGMA module_list')}
    try:
        db.execute('CREATE VIRTUAL TABLE probe USING fts5(title)')
    except sqlite3.OperationalError as exc:
        assert 'no such module: fts5' in str(exc), exc
    else:
        raise AssertionError('FTS5 still available')
    db.execute('CREATE TABLE albums(id INTEGER PRIMARY KEY, title TEXT)')
    db.execute("INSERT INTO albums(title) VALUES ('Test')")
    assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
print('SQLite', sqlite3.sqlite_version, 'without FTS5 OK')

from pathlib import Path
import platform
import struct
import ctypes

assert platform.machine() == 'x86_64' and struct.calcsize('P') == 8
for name in ['libcjson.so.1', 'libcjson_utils.so.1', 'librist.so.4', 'libsqlite3.so.0']:
    path = Path('/usr/lib/x86_64-linux-gnu') / name
    with path.open('rb') as f:
        header = f.read(20)
    assert header[:6] == b'\x7fELF\x02\x01' and header[18:20] == b'\x3e\x00', name
    ctypes.CDLL(str(path))
print('ELF64 x86-64 OK')

import subprocess
import shutil
assert not shutil.which('sqlite3')
libdir = Path('/usr/lib/x86_64-linux-gnu')
for tool in ('ffmpeg', 'ffprobe', 'fpcalc', 'rsgain'):
    deps = subprocess.check_output(['ldd', shutil.which(tool)], text=True)
    assert 'not found' not in deps and 'libcjson_utils' not in deps
    paths = [Path(row.split()[2]).resolve() for row in deps.splitlines()
             if row.strip().startswith('libcjson.so.1 =>')]
    assert paths == [(libdir / 'libcjson.so.1').resolve()], (tool, paths)
mapped = {Path(line.split()[-1]).resolve() for line in Path('/proc/self/maps').read_text().splitlines()
          if '/libsqlite3.so' in line}
assert mapped == {(libdir / 'libsqlite3.so.0').resolve()}, mapped
with sqlite3.connect(':memory:') as db:
    try:
        db.execute("SELECT load_extension('invalid')")
    except sqlite3.OperationalError as exc:
        assert 'not authorized' in str(exc) or 'no such function' in str(exc), exc
    else:
        raise AssertionError('extension loading enabled')
print('Runtime linkage OK')

import hashlib
sqlite_lib = mapped.pop()
version = subprocess.check_output(['dpkg-query', '-W', '-f=${Version}', 'libsqlite3-0'], text=True)
assert version == '3.45.1-1ubuntu2.15+suprabox1', version
# The minimal Ubuntu base excludes README.Debian through dpkg path-exclude.
verification = subprocess.check_output(['dpkg', '--verify', 'libsqlite3-0'], text=True)
for line in verification.splitlines():
    assert line.split() == ['missing', '/usr/share/doc/libsqlite3-0/README.Debian'], line
checksums = Path('/var/lib/dpkg/info/libsqlite3-0:amd64.md5sums').read_text().splitlines()
assert any(line.split()[-1] == str(sqlite_lib).lstrip('/') for line in checksums)

owner = subprocess.check_output(['dpkg-query','-S', str(sqlite_lib)], text=True)
assert owner.startswith('libsqlite3-0:amd64:'), owner
assert not any(Path('/usr/lib').rglob('*fts5*.so*'))
assert not any(Path('/opt').rglob('*fts5*.so*'))
with sqlite_lib.open('rb') as binary:
    print('SQLite', version, hashlib.file_digest(binary, 'sha256').hexdigest())
for name in ['libcjson.so.1', 'librist.so.4']:
    binary = (libdir / name).read_bytes()
    if name == 'libcjson.so.1':
        assert hashlib.sha256(binary).hexdigest() == '31e0b2f4647bc62ec2f64cd61607b7c7fdf988c94a7c496f473e1d5afa76ad32'
    else:
        assert b'cJSON_Compare\x00' not in binary
