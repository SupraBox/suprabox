"""Synthetic files only. No decoder or analysis subprocess during describe()."""
import json
import math
from pathlib import Path
import tempfile
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.id3 import TXXX
from mutagen.mp3 import MP3
from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus

from audio_signal import describe
import catalog
import library_ui as lib
import pipeline as m


def probe(path, key='a', mode='track'):
    with patch('subprocess.Popen',side_effect=AssertionError('unexpected process')):
        data = describe(path,key,mode)
    assert str(root) not in json.dumps(data,allow_nan=False)
    assert data['requested']==mode and data['reason']
    return data


def neutral(data):
    assert data['db']==0 and data['effective']=='off',data


def generate(name):
    path = root/name
    m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=1:r=96000','-ac','2',path])
    return path


def index():
    lib.data = dict(files={p.stem:catalog.read(p,'library',p.name,catalog.stamp(p)) for p in (a,b,o)})


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    m.LIBRARY = root
    a,b,o,mp = map(generate,['a.flac','b.flac','copy.opus','direct.mp3'])
    for i,p in enumerate((a,b,o)):
        f = OggOpus(p) if p==o else FLAC(p)
        f.update(dict(tracknumber='1',tracktotal='1',discnumber=str(i+1),disctotal='2',
                      musicbrainz_albumid='12345678-1234-4234-8234-123456789012',
                      replaygain_album_gain='+6 dB',replaygain_track_gain='-4 dB',
                      replaygain_track_peak='0.8' if i else '0.2'))
        f.save()
    index()
    off = probe(a,mode='off')
    neutral(off)
    assert (off['codec'],off['rateHz'],off['bits'],off['channels'])==('FLAC',96000,16,2)
    assert probe(a)['db']==-4
    first = probe(a,mode='album')
    assert first==probe(b,'b','album'),first
    assert first['effective']=='album' and first['peak']==.8 and first['requestedDb']==6
    assert math.isclose(first['db'],-1-20*math.log10(.8))
    neutral(probe(o,'copy','album'))
    lib.data['files']['b']['release']='different'
    neutral(probe(a,mode='album'))
    index()
    lib.data['files']['b']['disc']=1
    neutral(probe(a,mode='album'))
    index()
    f=FLAC(b)
    f['replaygain_album_gain']='-2 dB'
    f.save()
    neutral(probe(a,mode='album'))  # stale sibling
    index()
    neutral(probe(a,mode='album'))  # inconsistent gains
    f=FLAC(a)
    for value in (['1 dB','2 dB'],'NaN dB','+90 dB'):
        f['replaygain_track_gain']=value
        f.save()
        neutral(probe(a))
    f['replaygain_track_gain']='+5 dB'
    del f['replaygain_track_peak']
    f.save()
    neutral(probe(a))
    f=OggOpus(o)
    del f['replaygain_track_gain']
    f['r128_track_gain']='-1792'
    f.save()
    preview='f'*32+'-0'
    d=probe(o,preview)
    assert (d['codec'],d['rateHz'],d['bits'],d['origin'],d['db'])==('Opus',48000,None,'R128',-2)
    neutral(probe(o,preview,'album'))
    f['replaygain_track_gain']='-2 dB'
    f.save()
    assert probe(o,preview)['origin']=='ReplayGain'
    f['r128_track_gain']='0'
    f.save()
    neutral(probe(o,preview))
    del f['replaygain_track_gain']
    f['r128_track_gain']='32768'
    f.save()
    neutral(probe(o,preview))
    f['r128_track_gain']='-1792'
    f.save()
    with o.open('r+b') as out:
        page=OggPage(out)
        h=page.packets[0]
        page.packets[0]=h[:16]+bytes([0,5])+h[18:]
        out.seek(0)
        out.write(page.write())
    d=probe(o,preview)
    assert d['headerDb']==5 and d['db']==-2 and d['peak'] is None
    f=MP3(mp)
    f.tags.add(TXXX(encoding=3,desc='REPLAYGAIN_TRACK_GAIN',text=['-3.0 dB']))
    f.save()
    d=probe(mp)
    assert d['codec']=='MP3' and d['bits'] is None and d['db']==-3,d
    a.write_bytes(b'broken')
    neutral(probe(a))
    print('Local signal: formats, track, album, preview, headroom and invalid inputs OK')
