"""Reuse only verified files from the same album's last successful preparation."""
import hashlib
import shutil
from mutagen.flac import FLAC
from checks import audio_sig


def audio_key(path):
    info=FLAC(path).info
    return (audio_sig(path)[0], info.sample_rate, info.channels,
            info.bits_per_sample, info.total_samples)


def intact(path, hashes):
    if path.is_symlink() or not path.is_file() or path.name not in hashes:
        return False
    with path.open('rb') as f:
        return hashlib.file_digest(f,'sha256').hexdigest()==hashes[path.name]


def reusable(work, job, kbps):
    hashes=job.get('hashes') or {}
    if job.get('kbps')!=kbps or not hashes:
        return {}
    result={}
    for master in (work/'flac').glob('*.flac'):
        opus=work/'opus'/master.with_suffix('.mp3' if job.get('delivery')=='mp3' else '.opus').name
        if intact(master,hashes) and intact(opus,hashes):
            result[audio_key(master)]=opus
    return result


def recover(work):
    backup=work.with_suffix('.previous')
    if backup.exists():
        if work.exists():
            shutil.rmtree(backup)
        else:
            backup.rename(work)


def commit(work, stage, save, **fields):
    backup=work.with_suffix('.previous')
    if work.exists():
        work.rename(backup)
    try:
        stage.rename(work)
        save(**fields)
    except Exception:
        if work.exists():
            work.rename(stage)
        if backup.exists():
            backup.rename(work)
        raise
    if backup.exists():
        shutil.rmtree(backup,ignore_errors=True)
