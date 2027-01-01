"""Offline FLAC repair regression cases, generated entirely in a temporary tree."""
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

import pipeline as m
from repair_audio import compare


def signal(path, frequency=240, seconds=23):
    m.run(['ffmpeg','-v','error','-f','lavfi','-i',
           f'aevalsrc=0.25*sin(6.283*t*({frequency}+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d={seconds}:s=48000',
           '-ac','2',path])
    return path


with tempfile.TemporaryDirectory() as work, patch.object(m,'STATE',Path(work)):
    root = Path(work)
    source = signal(root/'new.flac')
    wrong = signal(root/'other.flac',940)
    longer = signal(root/'long.flac',seconds=26)
    short = signal(root/'short.flac',seconds=2)
    old = root/'old.flac'
    opus = root/'old.opus'
    m.run(['ffmpeg','-v','error','-i',source,'-sample_fmt','s16',old])
    m.run(['ffmpeg','-v','error','-i',source,'-c:a','libopus','-b:a','192k',opus])
    damaged = root/'damaged.flac'
    damaged.write_bytes(old.read_bytes()[:-1000])
    incomplete = root/'incomplete.opus'
    data = opus.read_bytes()
    incomplete.write_bytes(data[:data.rindex(b'OggS')])
    invalid = root/'bad.opus'
    invalid.write_bytes(b'not opus')
    before = {p:m.digest(p) for p in root.iterdir()}
    result = compare(source,old,None)
    assert json.loads(json.dumps(result,allow_nan=False)) == result
    assert set(result)=={'healthy','match','reference','delta','oldQuality','newQuality','reason'}
    assert result['match'] and result['healthy'] and result['reference']=='FLAC',result
    assert result['delta']==0 and '16 bits' in result['oldQuality'] and '48000 Hz' in result['newQuality']
    result = compare(source,wrong,opus)
    assert result['healthy'] and not result['match'] and result['reference']=='FLAC',result
    result = compare(source,longer,opus)
    assert not result['match'] and result['delta']==3
    assert not compare(short,short,opus)['match']
    result = compare(source,damaged,opus)
    assert not result['healthy'] and result['reference']=='Opus' and result['match'],result
    assert not compare(wrong,damaged,opus)['match']
    for fallback in (None,invalid,incomplete):
        result = compare(source,damaged,fallback)
        assert not result['healthy'] and not result['match'] and result['reference']=='' and result['delta'] is None
    for bad in (damaged,opus,root/'missing.flac'):
        try:
            compare(bad,old,opus)
        except ValueError:
            pass
        else:
            raise AssertionError('Invalid source accepted')
    assert all(m.digest(p)==digest for p,digest in before.items())
    print('Repair: FLAC integrity, quality, fingerprints, duration, fallback and immutable originals OK')
