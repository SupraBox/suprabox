"""One disposable, seekable audio resource per active cast."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import module_policy

import mutagen
from mutagen.mp3 import BitrateMode
import batch_audio
import catalog
import library_ui as lib


class ConversionError(Exception):
    pass


_guard = threading.Lock()
_processes = set()


def cancel_all():
    with _guard:
        for process in _processes:
            process.kill()


def _convert(args, *, timeout, stderr):
    with _guard:
        if not module_policy.enabled('dlna'):
            raise ConversionError('DLNA désactivé.')
        process = subprocess.Popen(args, stderr=stderr)
        _processes.add(process)
    try:
        if process.wait(timeout=timeout):
            raise ConversionError('Conversion interrompue.')
    finally:
        with _guard:
            _processes.remove(process)
        if process.poll() is None:
            process.kill()
            process.wait()


def source(key):
    """Reuse the same conservative master matching as album maintenance."""
    track = lib.data['files'].get(key)
    if not track or track['codec']!='Opus':
        return key
    for album in lib.albums.values():
        if not any(f['id']==key for f in album['files']):
            continue
        masters = [f for f in album['files'] if f['root']=='archive' and f['codec']=='FLAC']
        master = batch_audio.target(track,masters,album.get('audioConfirmed',False)) if masters else None
        if master:
            try:
                catalog.checked(master)
                return master['id']
            except (OSError,ValueError,RuntimeError):
                pass
        break
    return key


def compatible(info):
    return (info.layer==3 and info.bitrate_mode==BitrateMode.CBR and
            info.bitrate<=320000 and info.sample_rate in (32000,44100,48000))


def direct_mp3(path):
    if path.suffix.lower()!='.mp3':
        return False
    try:
        return compatible(mutagen.File(path).info)
    except (AttributeError,mutagen.MutagenError,OSError) as exc:
        raise ConversionError('MP3 illisible.') from exc


def duration(path):
    try:
        return float(mutagen.File(path).info.length)
    except (AttributeError,ValueError,mutagen.MutagenError,OSError) as exc:
        raise ConversionError('Durée audio illisible.') from exc


def segment(path,offset):
    """Remux MP3/WMA. Rebuild FLAC frame numbers and STREAMINFO losslessly."""
    remaining=duration(path)-offset
    flac=path.suffix.lower()=='.flac'
    size=path.stat().st_size
    codec=['-c:a','copy']
    if flac:
        info=mutagen.File(path).info
        size=max(size,int(remaining*info.sample_rate*info.channels*4))
        codec=['-c:a','flac','-compression_level','1']
    if remaining<=0 or size>(256_000_000 if flac else 73_000_000) or shutil.disk_usage('/tmp').free<size+8*1024**2:
        raise ConversionError('Déplacement indisponible pour cette taille ou position.')
    temp=tempfile.TemporaryDirectory(prefix='suprabox-seek-',dir='/tmp')
    dst=Path(temp.name)/('audio'+path.suffix.lower())
    try:
        _convert(['ffmpeg','-nostdin','-v','error','-ss',str(offset),'-i',path,
                        '-map','0:a:0','-map_metadata','-1','-map_chapters','-1',*codec,dst],
                       timeout=15,stderr=subprocess.DEVNULL)
        if abs(duration(dst)-remaining)>1.5:
            raise ValueError
        return temp,dst
    except Exception as exc:
        temp.cleanup()
        raise ConversionError('Le récepteur et la reprise par extrait ont refusé le déplacement.') from exc


def prepare(path,wma=False):
    try:
        info = mutagen.File(path).info
    except (AttributeError,mutagen.MutagenError,OSError) as exc:
        raise ConversionError('Source audio illisible.') from exc
    if not wma and path.suffix.lower()=='.mp3' and compatible(info):
        return None
    label='WMA' if wma else 'MP3'
    if not 0<info.length<=1800:
        raise ConversionError(f'Conversion {label} limitée à 30 minutes. Essaie le format original.')
    if shutil.disk_usage('/tmp').free<40_000*(info.length+2)+32*1024**2:
        raise ConversionError(f'Espace temporaire insuffisant pour le {label}.')
    temp = tempfile.TemporaryDirectory(prefix='suprabox-audio-',dir='/tmp')
    dst = Path(temp.name)/('audio.wma' if wma else 'audio.mp3')
    try:
        _convert(['ffmpeg','-nostdin','-v','error','-xerror','-i',path,'-map','0:a:0',
                        '-map_metadata','-1','-map_chapters','-1','-c:a','wmav2' if wma else 'libmp3lame','-b:a','192k' if wma else '320k',
                        '-ar','48000','-ac','2','-threads','1','-fs','73000000',dst],
                       timeout=90,stderr=subprocess.DEVNULL)
        result = mutagen.File(dst).info
        valid = (result.bitrate==192000 and result.sample_rate==48000 and result.channels==2) if wma else (compatible(result) and result.bitrate==320000)
        if not valid or abs(info.length-result.length)>.2:
            raise ValueError
        return temp
    except Exception as exc:
        temp.cleanup()
        raise ConversionError(f'Conversion {label} impossible ou incomplète.') from exc
