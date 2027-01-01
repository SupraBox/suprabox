"""Typed single-file worker operations. Never accept paths or CLI arguments in options.

probe {deep: true, flac: bool} -> integrity (ok|invalid)
probe {} -> codec, rateHz, channels, duration (seconds)
encode {format: opus|mp3, kbps: int} -> file, codec, kbps, bytes (FLAC source)
gain {} -> file, codec, bytes (track ReplayGain on a copy, no album inference)
extract -> import_tasks contract. All output names are relative to destination.
"""
import json
import math
import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile

GIB = 1024**3
MAX_SOURCE = 12 * GIB
MAX_OUTPUT = 24 * GIB
MAX_RESULT = 256 * 1024
FORMATS = {'flac':'flac', 'opus':'ogg', 'mp3':'mp3'}
ENV = {'PATH':'/usr/bin:/bin:/usr/local/bin', 'HOME':'/tmp', 'LANG':'C.UTF-8',
       'OPENBLAS_NUM_THREADS':'1', 'OMP_NUM_THREADS':'1'}


def require(ok):
    if not ok:
        raise ValueError('Requête ou fichier audio invalide.')


def regular(info):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _outputs(root):
    count = size = 0
    files = set()

    def walk(folder, depth):
        nonlocal count, size
        require(depth <= 24)
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                require(count <= 8192)
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    walk(entry.path, depth + 1)
                else:
                    regular(info)
                    files.add(Path(entry.path).relative_to(root).as_posix())
                    size += info.st_size
                    require(size <= MAX_OUTPUT)
    walk(root, 0)
    return files


def _run(args, timeout, fds=(), capture=False):
    with tempfile.TemporaryFile() as output:
        subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output if capture else subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=timeout, env=ENV, pass_fds=fds)
        if capture:
            output.seek(0)
            data = output.read(4097)
            require(len(data) <= 4096)
            return json.loads(data)


def _probe(src):
    head = os.pread(src, 4, 0)
    codec = {b'fLaC':'flac', b'OggS':'opus'}.get(head, 'mp3')
    require(codec != 'mp3' or head.startswith(b'ID3') or
            len(head) == 4 and head[0] == 255 and head[1] & 224 == 224)
    # Force a single demuxer. No playlist, redirect, remote URL or user input path.
    args = ['-v','error','-protocol_whitelist','file','-f',FORMATS[codec],
            '-threads','1','-i',f'/proc/self/fd/{src}']
    data = _run(['ffprobe',*args,'-select_streams','a:0','-show_entries',
                 'stream=codec_name,sample_rate,channels:format=duration','-of','json'],
                30, (src,), True)
    stream, = data['streams']
    rate, channels = int(stream['sample_rate']), stream['channels']
    duration = float(data['format']['duration'])
    require(stream['codec_name'] == codec and 8000 <= rate <= 384000 and
            1 <= channels <= 8 and math.isfinite(duration) and 0 < duration <= 6*3600)
    return dict(codec=codec, rateHz=rate, channels=channels, duration=duration), args


DEMUX = {'.mp3':'mp3','.opus':'ogg','.ogg':'ogg','.oga':'ogg','.flac':'flac',
         '.m4a':'mov','.mp4':'mov','.wav':'wav','.aiff':'aiff','.aif':'aiff',
         '.wma':'asf','.ape':'ape','.wv':'wv'}


def _integrity(src, suffix, options):
    require(options.keys() == {'deep','flac'} and options['deep'] is True and
            type(options['flac']) is bool and suffix in DEMUX)
    path = f'/proc/self/fd/{src}'
    if options['flac']:
        cmd = ['flac','--silent','--test',path]
    else:
        cmd = ['ffmpeg','-nostdin','-v','error','-xerror','-err_detect','explode',
               '-protocol_whitelist','file','-f',DEMUX[suffix],'-threads','1',
               '-i',path,'-map','0:a:0','-f','null','-']
    try:
        _run(cmd,900,(src,))
    except subprocess.CalledProcessError as exc:
        # Missing binaries, signals, timeouts and loader errors are service failures.
        if exc.returncode <= 0 or exc.returncode in (126,127):
            raise
        return dict(integrity='invalid')
    return dict(integrity='ok')


def _audio(operation, src, dest, options, suffix):
    if operation == 'probe' and options:
        return _integrity(src,suffix,options)
    require(operation in ('probe','gain','encode'))
    require(options.keys() <= ({'format','kbps'} if operation == 'encode' else set()))
    info, args = _probe(src)
    if operation == 'probe':
        return info
    if operation == 'gain':
        codec = info['codec']
        path = dest / ('gain.' + codec)
        with os.fdopen(os.dup(src),'rb') as original, path.open('xb') as copy:
            original.seek(0)
            shutil.copyfileobj(original, copy, 1024**2)
        _run(['rsgain','custom','-l','-18','-c','p','-s','i','-o','d',str(path)], 600)
        result = dict(codec=codec)
    else:
        codec = options.get('format','opus')
        require(info['codec'] == 'flac' and codec in ('opus','mp3'))
        mp3 = codec == 'mp3'
        kbps = options.get('kbps',320 if mp3 else 256)
        require(type(kbps) is int and (kbps in (192,256,320) if mp3 else 96 <= kbps <= 320))
        require(not mp3 or info['channels'] <= 2)
        path = dest / ('audio.' + codec)
        rate = 44100 if mp3 and info['rateHz'] % 44100 == 0 else 48000
        settings = ['-c:a','libmp3lame'] if mp3 else ['-c:a','libopus','-vbr','on']
        with path.open('xb') as output:
            _run(['ffmpeg','-nostdin','-xerror',*args,'-map','0:a:0','-map_metadata','-1',
                  '-map_chapters','-1',*settings,'-ar',str(rate),'-b:a',str(kbps)+'k',
                  '-threads','1','-f',codec,'-y',f'/proc/self/fd/{output.fileno()}'],
                 900,(src,output.fileno()))
        result = dict(codec=codec,kbps=kbps)
    size = regular(path.lstat())[2]
    require(size > 0)
    return dict(result,file=path.name,bytes=size)


def execute(operation, source, destination, options):
    """Run inside the isolated Linux worker. Only consume out/ after a successful result."""
    source, dest = Path(source).absolute(), Path(destination).absolute()
    require(source.resolve() == source and dest.resolve() == dest and
            dest.is_dir() and not any(dest.iterdir()) and type(options) is dict)
    before = regular(source.lstat())
    require(0 < before[2] <= MAX_SOURCE)
    target = dest.stat()
    if operation == 'extract':
        require(not options and source.suffix == '.zip')
        import import_tasks
        result = import_tasks.extract(source, dest, options)
    else:
        require(before[2] <= 2*GIB)
        with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),'rb') as f:
            require(regular(os.fstat(f.fileno())) == before)
            result = _audio(operation, f.fileno(), dest, options, source.suffix.lower())
    require(source.resolve() == source and regular(source.lstat()) == before)
    require(dest.resolve() == dest and os.path.samestat(target,dest.lstat()))
    files = _outputs(dest)
    require(type(result) is dict and len(json.dumps(result,allow_nan=False)) <= MAX_RESULT)
    if operation == 'probe':
        require(not files)
    elif operation in ('encode','gain'):
        require(files == {result['file']})
    elif operation == 'extract':
        require(set(result) == {'files'} and type(result['files']) is list)
        require(len(files) == len(result['files']))
        for name in result['files']:
            require(isinstance(name,str) and '\\' not in name and not Path(name).is_absolute()
                    and not {'','.','..'}.intersection(name.split('/')) and name in files)
        require(files == set(result['files']))
    return result
