"""mpv plays private files or opaque names on the configured loopback server."""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import threading
import time


class EngineError(RuntimeError):
    pass


@dataclass(frozen=True)
class Output:
    kind: str
    card: str = ''
    device: int = 0

    def option(self):
        if self.kind == 'airplay' and re.fullmatch(r'/tmp/sb-raop-[a-zA-Z0-9_]+/native', self.card):
            return '--audio-device=pulse/suprabox'
        if self.kind == 'null' and self.card == '' and self.device == 0:
            return '--ao=null'
        if (self.kind not in ('hdmi', 'usb') or not isinstance(self.card, str)
                or not re.fullmatch('[A-Za-z0-9_]{1,32}', self.card)
                or type(self.device) is not int or not 0 <= self.device <= 255):
            raise ValueError('Sortie ALSA invalide')
        return f'--audio-device=alsa/plughw:CARD={self.card},DEV={self.device}'


def _arguments(output, fd, streaming=False):
    # mpv selects the ALSA driver from the explicit device. No automatic output.
    args = ['mpv', '--no-config', '--idle=yes', '--no-terminal', '--no-video',
            '--audio-display=no', '--no-osc', '--no-load-scripts', '--no-ytdl',
            '--no-input-default-bindings', '--no-resume-playback', '--no-sub-auto',
            '--no-audio-file-auto', '--no-access-references', '--demuxer=lavf',
            '--demuxer-lavf-o=format_whitelist=[flac,ogg,mp3,wav],protocol_whitelist=file',
            '--ad-lavc-threads=1', '--volume-max=100',
            '--demuxer-max-back-bytes=512KiB', '--audio-channels=stereo',
            '--no-audio-fallback-to-null', output.option(), f'--input-ipc-client=fd://{fd}']
    if output.kind == 'airplay':
        args.extend(['--audio-samplerate=44100','--audio-format=s16','--volume=65'])
    if output.kind == 'hdmi':
        # Keep the HDMI clock and stereo PCM rate stable across mixed-rate tracks.
        args.extend(['--audio-samplerate=48000', '--gapless-audio=yes',
                     '--audio-stream-silence=yes'])
    if streaming:
        args.extend(['--cache=yes','--cache-secs=8','--demuxer-max-bytes=8MiB',
                     '--prefetch-playlist=yes','--network-timeout=12'])
    else:
        args.extend(['--cache=no','--demuxer-max-bytes=2MiB'])
    if sys.platform == 'darwin':
        args.append('--no-media-controls')
    return args


class Engine:
    """One serialized local queue and one private mpv process per context."""
    def __init__(self, spool, output, *, stream_port=None):
        if stream_port is not None and (type(stream_port) is not int or not 1024<=stream_port<=65535):
            raise ValueError('Port audio invalide')
        self._stream_port = stream_port
        self._root = Path(spool).absolute()
        if (not self._root.is_dir() or self._root.resolve() != self._root
                or self._root.stat().st_uid != os.getuid() or self._root.stat().st_mode & 0o077):
            raise ValueError('Dossier audio privé requis')
        self._output = output
        self._lock = threading.RLock()
        self._number = 0
        self._status = 'idle'
        self._proc = None
        self._socket, child = socket.socketpair()
        self._reader = self._socket.makefile('rb')
        try:
            with child:
                fd = child.fileno()
                env = {k:v for k,v in os.environ.items() if not k.lower().endswith('_proxy')}
                if output.kind=='airplay':
                    env['PULSE_SERVER']='unix:'+output.card
                self._proc = subprocess.Popen(_arguments(output, fd, stream_port is not None),
                    pass_fds=(fd,), env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._get('idle-active')
        except BaseException:
            self.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        with self._lock:
            self._reader.close()
            self._socket.close()
            p, self._proc = self._proc, None
            if p is not None:
                try:
                    p.wait(timeout=.5)
                except subprocess.TimeoutExpired:
                    p.terminate()
                    try:
                        p.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()

    def _command(self, *args, optional=False):
        if self._proc is None:
            raise EngineError('Moteur audio fermé')
        self._number += 1
        deadline = time.monotonic() + (10 if self._number==1 else 3)
        try:
            self._socket.settimeout(3)
            self._socket.sendall(json.dumps(dict(command=args, request_id=self._number)).encode()+b'\n')
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                self._socket.settimeout(left)
                line = self._reader.readline(65537)
                if not line.endswith(b'\n') or len(line) > 65536:
                    raise OSError
                msg = json.loads(line)
                event = msg.get('event')
                if event == 'file-loaded':
                    self._status = 'ready'
                elif event == 'start-file':
                    self._status = 'loading'
                elif event == 'end-file':
                    self._status = {'error':'error','eof':'ended'}.get(msg.get('reason'),'idle')
                if msg.get('request_id') != self._number:
                    continue
                if msg.get('error') == 'success':
                    return msg.get('data')
                if optional and msg.get('error') == 'property unavailable':
                    return None
                raise EngineError('Commande mpv refusée')
        except (OSError, ValueError) as exc:
            self.close()
            raise EngineError('Communication mpv interrompue') from exc

    def _get(self, name):
        return self._command('get_property', name, optional=True)

    def _source(self, name):
        if not isinstance(name,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}\.(flac|mp3|opus|wav)', name):
            raise ValueError('Nom audio invalide')
        if self._stream_port is not None:
            return f'http://127.0.0.1:{self._stream_port}/{name}'
        path = self._root / name
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or path.resolve() != path
                or not 0 < info.st_size <= 2**31):
            raise ValueError('Source audio invalide')
        with path.open('rb') as f:
            head = f.read(12)
        valid = {'.flac': head.startswith(b'fLaC'), '.opus': head.startswith(b'OggS'),
                 '.wav': head.startswith(b'RIFF') and head[8:] == b'WAVE',
                 '.mp3': head.startswith(b'ID3') or (len(head)>1 and head[0]==255 and head[1]&224==224)}
        if not valid[path.suffix]:
            raise ValueError('Format audio inattendu')
        return str(path)

    def play(self, names, *, resume_ms=0):
        """Replace the queue. mpv handles natural transitions without a polling loop."""
        with self._lock:
            if not isinstance(names,(list,tuple)) or not 1 <= len(names) <= 100:
                raise ValueError('File audio invalide')
            paths = [self._source(n) for n in names]
            self._command('set_property','pause',True)
            try:
                self._command('loadfile',paths[0],'replace')
                if resume_ms:
                    self.seek(resume_ms)
                for path in paths[1:]:
                    self._command('loadfile',path,'append')
                self.pause(False)
            except EngineError:
                if self._proc is not None:
                    self.stop()
                raise

    def set_next(self, current, upcoming):
        """Keep exactly the playing item and at most one speculative successor."""
        with self._lock:
            if self._stream_port is None or self._get('path') != self._source(current):
                raise EngineError('Lecture modifiée')
            self._command('playlist-clear')
            if upcoming:
                self._command('loadfile',self._source(upcoming),'append')

    def volume(self, desired=None):
        """Read software volume or take one verified step, never amplify."""
        with self._lock:
            level = self._get('volume')
            if type(level) not in (float, int) or not 0 <= level <= 100:
                raise EngineError('Volume mpv indisponible')
            current = round(level)
            if desired is not None:
                if type(desired) is not int or not 0 <= desired <= 100 or abs(desired-current) > 5:
                    raise ValueError('Pas de volume invalide')
                if desired != current:
                    self._command('set_property', 'volume', desired)
            return current if desired is None else desired

    def mute(self, desired=None):
        with self._lock:
            if desired is not None:
                if type(desired) is not bool:
                    raise ValueError('Sourdine invalide')
                self._command('set_property', 'mute', desired)
            state = self._get('mute')
            if type(state) is not bool or (desired is not None and state != desired):
                raise EngineError('Sourdine mpv indisponible')
            return state

    def pause(self, value=True):
        if type(value) is not bool:
            raise ValueError('Pause invalide')
        with self._lock:
            self._command('set_property','pause',value)

    def seek(self, position_ms):
        with self._lock:
            # The Core may request resume immediately after Play. Keep this
            # bounded inside the relay command deadline and never seek a successor.
            index = self._get('playlist-pos')
            deadline = time.monotonic() + 1.5
            duration = self._get('duration')
            while not duration and self._stream_port and time.monotonic() < deadline:
                if index is None or index < 0 or self._status in ('error','ended'):
                    break
                time.sleep(.05)
                duration = self._get('duration')
            if index != self._get('playlist-pos'):
                raise EngineError('Lecture modifiée')
            if type(position_ms) is not int or not duration or not 0 <= position_ms < duration*1000:
                raise ValueError('Position invalide')
            self._command('seek',position_ms/1000,'absolute+exact')

    def next(self):
        with self._lock:
            index = self._get('playlist-pos')
            if index is None or index < 0 or index+1 >= self._get('playlist-count'):
                return False
            self._command('playlist-next','weak')
            return True

    def stop(self):
        with self._lock:
            self._command('stop')
            self._status = 'idle'

    def state(self):
        with self._lock:
            for _ in range(3):
                index = self._get('playlist-pos')
                count = self._get('playlist-count')
                paused = self._get('pause')
                pos = self._get('time-pos')
                duration = self._get('duration')
                driver = self._get('current-ao')
                if index == self._get('playlist-pos'):
                    break
            else:
                raise EngineError('Transition audio en cours')
            status = self._status
            if status == 'ready':
                status = ('paused' if paused else 'playing') if driver else 'loading'
            return dict(state=status, index=index if index is not None and index>=0 else None,
                        count=count, positionMs=round((pos or 0)*1000),
                        durationMs=round(duration*1000) if duration else None,
                        output=self._output.kind, driver=driver)
