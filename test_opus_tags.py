"""Simulate a MusicBrainz match with a different track order."""
import json
import shutil
import uuid
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
from mutagen.oggopus import OggOpus
from mutagen.flac import FLAC
from PIL import Image
import pipeline as m
import maintenance as mt
import library_ui as ui
import catalog
from tags import opus_cover


with TemporaryDirectory() as t:
    for name in ('STATE','LIBRARY','ARCHIVE'):
        setattr(m,name,Path(t)/name)
        (Path(t)/name).mkdir()
    rid,old=[str(uuid.uuid4()) for _ in range(2)]
    Image.new('RGB',(90,90),'green').save(m.ARCHIVE/'cover.jpg')
    saved={}
    for i in range(1,4):
        source=m.ARCHIVE/f'{i}.flac'
        dest=m.LIBRARY/f'{i}.opus'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=frequency={330*i}:duration=3',source])
        ref=FLAC(source)
        ref.update(dict(artist='Artist',title=f'Track {i}',album='Album',tracknumber=str(i),musicbrainz_albumid=rid))
        ref.save()
        m.run(['ffmpeg','-loglevel','error','-i',source,'-c:a','libopus',dest])
        op=OggOpus(dest)
        op.update(dict(musicbrainz_albumid=old,tracknumber=str(4-i),tracktotal='3',lyrics='test',
                       replaygain_track_gain='-3 dB',r128_album_gain='-123',
                       metadata_block_picture=opus_cover([m.art(m.ARCHIVE,m.ARCHIVE,ref)])))
        op.save()
        saved[dest]=m.digest(dest),mt.opus_signature(dest),m.digest(source)
    def lookup(inputs,tmp,tagged,choice):
        assert choice==rid and not list(inputs.glob('*.flac'))
        for p in inputs.glob('*.opus'):
            op=OggOpus(p)
            assert 'musicbrainz_albumid' not in op
            i=op['title'][0][-1]
            op.update(dict(musicbrainz_albumid=rid,musicbrainz_trackid=str(uuid.uuid4()),
                           title='New '+i,tracknumber=i,tracktotal='3'))
            op.save()
            shutil.copyfile(p,tagged/(i+'.opus'))
        (tmp/'distance.json').write_text(json.dumps(dict(release=rid,edition='remastered',albumTags={},
                                                        trackTags={str(i):{} for i in range(1,4)})))
    ui.refresh()
    album=next(iter(ui.albums.values()))
    assert album['match'] and album['issue'] and album['retagOpus']
    with patch('pipeline.beet_import',lookup):
        ui.execute('retag-opus',album['id'],rid)
    assert ui.plan and ui.plan['kind']=='retag-opus',ui.state
    for p in saved:
        assert saved[p][0]==m.digest(p)
    job=ui.plan
    with patch('jelly.notify') as notify:
        ui.execute('publish',job['id'],None)
        notify.assert_called_once_with(list(saved),'Modified')
    for p,(digest,sig,source_digest) in saved.items():
        assert mt.opus_signature(p)==sig
        assert m.digest(m.ARCHIVE/(p.stem+'.flac'))==source_digest
        backup=m.STATE/'backups'/job['id']/p.name
        assert m.digest(backup)==digest
        audio=OggOpus(p)
        assert audio['title']==['New '+p.stem] and audio['album']==['Album (Remastered)']
        for k in ('metadata_block_picture','lyrics','replaygain_track_gain','r128_album_gain'):
            assert audio[k]==OggOpus(backup)[k]
    print('Retag Opus, ordre inversé, paquets intacts, sauvegarde et notification OK')
