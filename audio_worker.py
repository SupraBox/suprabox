"""One offline worker. A stale .claimed job is never retried, even after a crash.

Use a dedicated UID and /jobs volume with a quota, network_mode: none, read-only
application image, writable /tmp, container memory, CPU and PID limits. Only the
trusted client and worker may write to /jobs. The client owns expired-job cleanup.
"""
import json
import os
from pathlib import Path
import re
import resource
import signal
import socket
import subprocess
import sys
import tempfile
import time

import audio_tasks as tasks
from audio_tasks import require

ROOT = Path('/jobs')
SCRIPT = Path(__file__).resolve()
REQUEST_LIMIT = 16384
TIMEOUT = 1200
DIR = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
CREATE = os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY
FAIL = dict(ok=False,error='Tâche refusée ou traitement impossible.')


def _offline():
    # Docker Desktop may expose dormant tunnel interfaces even with network none.
    for _, name in socket.if_nameindex():
        if name != 'lo':
            require(not (int((Path('/sys/class/net') / name / 'flags').read_text(), 16) & 1))


def _limits():
    for key, value in ((resource.RLIMIT_CPU, 1000), (resource.RLIMIT_AS, 1536*1024**2),
                       (resource.RLIMIT_FSIZE, 12*tasks.GIB), (resource.RLIMIT_NOFILE, 96),
                       (resource.RLIMIT_CORE, 0)):
        hard = resource.getrlimit(key)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value,hard)
        resource.setrlimit(key,(value,value))


def _unique(items):
    obj = dict(items)
    require(len(items) == len(obj))
    return obj


def _child():
    _limits()
    _offline()
    with os.fdopen(os.open('request.json',os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),'rb') as f:
        stamp = tasks.regular(os.fstat(f.fileno()))
        require(0 < stamp[2] <= REQUEST_LIMIT)
        data = f.read(REQUEST_LIMIT+1)
        require(len(data) == stamp[2] and stamp == tasks.regular(os.lstat('request.json')))
    request = json.loads(data.decode('utf-8'),object_pairs_hook=_unique)
    require(type(request) is dict and request.keys() == {'operation','source','options'})
    name = request['source']
    require(isinstance(name,str) and re.fullmatch(r'input[.][a-z0-9]{1,10}',name))
    if request['operation'] == 'extract':
        require(name == 'input.zip')
    require(request['operation'] in ('probe','gain','encode','extract'))
    require(type(request['options']) is dict)
    json.dumps(request['options'],allow_nan=False)
    os.mkdir('out',0o700)
    result = tasks.execute(request['operation'], Path(name), Path('out'), request['options'])
    require(stamp == tasks.regular(os.lstat('request.json')))
    return result


def _run(fd):
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen([sys.executable,'-E','-s','-B',str(SCRIPT),'--child'],
                                cwd=f'/proc/self/fd/{fd}',env=tasks.ENV, start_new_session=True,
                                stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.DEVNULL)
        try:
            require(proc.wait(timeout=TIMEOUT) == 0)
        finally:
            # Also terminate any encoder left behind by a timed-out or killed child.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        output.seek(0)
        raw = output.read(tasks.MAX_RESULT+1)
        require(len(raw) <= tasks.MAX_RESULT)
        result = json.loads(raw)
        require(type(result) is dict)
        return result


def _exists(fd, name):
    try:
        os.stat(name,dir_fd=fd,follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False


def _process(fd):
    if not _exists(fd,'request.json') or _exists(fd,'result.json'):
        return False
    try:
        os.close(os.open('.claimed',CREATE,0o600,dir_fd=fd))
    except FileExistsError:
        return False
    os.fsync(fd)
    try:
        response = dict(ok=True,result=_run(fd))
    except Exception:
        response = FAIL
    with os.fdopen(os.open('.result.tmp',CREATE,0o600,dir_fd=fd),'w') as f:
        json.dump(response,f,allow_nan=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace('.result.tmp','result.json',src_dir_fd=fd,dst_dir_fd=fd)
    os.fsync(fd)
    return True


def run_once(root=ROOT):
    _offline()
    count = 0
    base = os.open(root,DIR)
    try:
        with os.scandir(base) as entries:
            for entry in entries:
                if not re.fullmatch('[a-f0-9]{32}',entry.name):
                    continue
                try:
                    fd = os.open(entry.name,DIR,dir_fd=base)
                    try:
                        count += int(_process(fd))
                    finally:
                        os.close(fd)
                except OSError:
                    # Concurrent client cleanup or a non-directory entry.
                    continue
    finally:
        os.close(base)
    return count


if __name__ == '__main__':
    if sys.argv[1:] == ['--child']:
        sys.stdout.write(json.dumps(_child(),allow_nan=False))
    else:
        os.umask(0o077)
        while True:
            if not run_once():
                time.sleep(.25)
