"""Offline RC7 end-to-end album simulation, rejection, apply and exact rollback."""
import base64
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch
from mutagen.flac import FLAC,Picture
from mutagen.oggopus import OggOpus
import pipeline as m
import catalog
import batch as b
import batch_audio as audio
import library_ui as lib

with tempfile.TemporaryDirectory() as tmp:
    for name in ('STATE','ARCHIVE','LIBRARY'):
        folder=Path(tmp)/name
        folder.mkdir()
        setattr(m,name,folder)
    release,old=[str(uuid.uuid4()) for _ in range(2)]
    pic=Picture()
    pic.type=3
    pic.mime='image/jpeg'
    pic.data=b'cover'
    art=base64.b64encode(pic.write()).decode()
    for d in (1,2):
        src=m.ARCHIVE/f'{d}.flac'
        dst=m.LIBRARY/f'{d}.opus'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
               f'aevalsrc=0.25*sin(6.283*t*({240+70*d}+90*sin(2*t)))+0.2*sin({2200+d*90}*t+300*sin(t*4)):d=13:s=48000',
               '-ac','2',src])
        fl=FLAC(src)
        fl.update(dict(album='Test',artist='Artist',title=f'Title {d}',discnumber=str(d),disctotal='2',
                       tracknumber='1',tracktotal='1',musicbrainz_trackid=str(uuid.uuid4()),musicbrainz_albumid=release,
                       composer=['One','Two']))
        fl.save()
        m.run(['ffmpeg','-loglevel','error','-i',src,'-c:a','libopus',dst])
        op=OggOpus(dst)
        op.update(dict(musicbrainz_albumid=old,replaygain_track_gain='-3 dB',r128_album_gain='-100',
                       metadata_block_picture=art,title=f'Original {d}'))
        op.save()
    lib.refresh()
    b.init()
    a,=lib.albums.values()
    assert audio.harmonization(a)[0]=='eligible',a
    for bad in (dict(a,audioConfirmed=True),dict(a,audioVersion=None),dict(a,evidence={'state':'different'})):
        assert audio.harmonization(bad)[0]=='blocked'
    flat=[dict(f,disc=1,discs=1,n=f['disc'],total=2) if f['codec']=='Opus' else f for f in a['files']]
    assert audio.harmonization(dict(a,files=flat))[0]=='manual'
    hashes={p:m.digest(p) for root in (m.ARCHIVE,m.LIBRARY) for p in root.iterdir()}
    job=b.create([a['id']],dict(ops=['harmonize'],force=False,threshold=192))
    entry=job['entries'][0]
    with patch.object(b,'progress',lambda _:None):
        b.simulate_one(job,entry,a,{})
    assert entry['changed']==2 and not entry['encoded']
    assert all(m.digest(p)==h for p,h in hashes.items())
    extra=m.ARCHIVE/'extra.flac'
    extra.touch()
    try:
        b.publish_one(job,entry)
        raise AssertionError('Changed FLAC folder accepted')
    except ValueError:
        pass
    extra.unlink()
    rows=b.publish_one(job,entry)
    for r in rows:
        op=OggOpus(m.LIBRARY/r['f']['rel'])
        assert op['musicbrainz_albumid']==[release] and op['composer']==['One','Two']
        assert op['metadata_block_picture']==[art] and op['r128_album_gain']==['-100']
        assert op['replaygain_track_gain']==['-3 dB'] and r['audio']==r['sig']
    job['phase']='apply'
    b.commit_changes(job,rows,{},entry)
    with patch.object(b.jelly,'enabled',return_value=True),patch.object(b.jelly,'notify') as notify,patch.object(lib,'refresh',side_effect=AssertionError):
        b.notify(job)
        assert len(notify.call_args.args[0])==2
    assert next(iter(lib.albums.values()))['exact']
    b.publish_one(job,entry,True)
    assert all(m.digest(p)==h for p,h in hashes.items())
    print('Harmonisation, index ciblé, notification et restauration OK')

    for path in m.LIBRARY.glob('*.opus'):
        op=OggOpus(path)
        op['musicbrainz_albumid']=release
        op.save()
    lib.refresh()
    a,=lib.albums.values()
    assert a['exact'] and not a['match'] and a['evidence']['titleMismatches']==2,a
    assert audio.harmonization(a)[0]=='eligible'
    assert audio.harmonization(dict(a,issue='invalid'))[0]=='blocked'
    assert audio.harmonization(dict(a,files=[dict(f,recording=old) if f['codec']=='Opus' else f for f in a['files']]))[0]=='blocked'
    for diff in (dict(titleStyles=1),dict(album=False)):
        candidate=dict(a,evidence={**a['evidence'],'titleMismatches':0,'titleStyles':0,'album':True,**diff})
        assert audio.harmonization(candidate)[0]=='eligible'
        assert audio.harmonization(dict(candidate,exact=False))[0]=='blocked'
    hashes={p:m.digest(p) for root in (m.ARCHIVE,m.LIBRARY) for p in root.iterdir()}
    job=b.create([a['id']],dict(ops=['harmonize'],force=False,threshold=192))
    entry=job['entries'][0]
    with patch.object(b,'progress',lambda _:None):
        b.simulate_one(job,entry,a,{})
    assert entry['changed']==2 and not entry['encoded'] and entry['titleDifferences']==2
    rows=b.publish_one(job,entry)
    assert all(r['audio']==r['sig'] for r in rows)
    b.publish_one(job,entry,True)
    assert all(m.digest(p)==h for p,h in hashes.items())
