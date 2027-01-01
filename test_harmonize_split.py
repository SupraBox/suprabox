"""Continuous 25-track Opus to 17+8 FLAC, end-to-end album simulation, rejection, apply and exact rollback."""
import base64
import tempfile
import uuid
from pathlib import Path
from unittest.mock import patch
from mutagen.flac import FLAC,Picture
from mutagen.oggopus import OggOpus
import pipeline as m
from flask import Flask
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
    for d in range(1,26):
        src=m.ARCHIVE/f'{d}.flac'
        dst=m.LIBRARY/f'{d}.opus'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
               f'aevalsrc=0.25*sin(6.283*t*({240+19*d}+90*sin(2*t)))+0.2*sin({2200+d*37}*t+300*sin(t*{3+d/13})):d=14:s=48000',
               '-ac','2',src])
        fl=FLAC(src)
        fl.update(dict(album='Test',artist='Artist',title=f'Title {d}',discnumber='1' if d<=17 else '2',disctotal='2',
                       tracknumber=str(d if d<=17 else d-17),tracktotal='17' if d<=17 else '8',musicbrainz_trackid=str(uuid.uuid4()),musicbrainz_albumid=release,
                       composer=['One','Two']))
        fl.save()
        m.run(['ffmpeg','-loglevel','error','-i',src,'-c:a','libopus',dst])
        op=OggOpus(dst)
        op.update(dict(discnumber='1',disctotal='1',tracknumber=str(d),tracktotal='25',musicbrainz_albumid=old,replaygain_track_gain='-3 dB',r128_album_gain='-100',
                       metadata_block_picture=art,title=f'Original {d}'))
        op.save()
    lib.refresh()
    b.init()
    a,=lib.albums.values()
    assert a['evidence']['ok']==25 and a['audioVersion'],a['evidence']
    assert audio.harmonization(a)[0]=='renumber',audio.harmonization(a)
    for problem in ['inverse','duplicate','missing','channels']:
        bad=dict(a,files=[dict(f) for f in a['files']])
        x,y=[f for f in bad['files'] if f['codec']=='Opus'][:2]
        if problem=='inverse': x['n'],y['n']=y['n'],x['n']
        if problem=='duplicate': x['fp']=y['fp']
        if problem=='missing': x['fp']=None
        if problem=='channels': x['channels']=1
        assert audio.harmonization(bad)[0] in ('manual','blocked'),problem
    hashes={p:m.digest(p) for root in (m.ARCHIVE,m.LIBRARY) for p in root.iterdir()}
    job=b.create([a['id']],dict(ops=['harmonize'],force=False,threshold=192))
    entry=job['entries'][0]
    with patch.object(b,'progress',lambda _:None):
        b.simulate_one(job,entry,a,{})
    assert entry['discSizes']==[17,8] and entry['changed']==25 and not entry['encoded']
    assert all(m.digest(p)==h for p,h in hashes.items())
    app=Flask(__name__)
    app.register_blueprint(b.bp)
    job['status']='review'
    body=dict(id=job['id'],ids=[a['id']])
    with patch.object(b,'active',job),patch.object(b,'can_write',return_value=True),patch.object(b,'start') as start:
        client=app.test_client()
        assert client.post('/batch/apply',json=body).status_code==409
        assert client.post('/batch/apply',json=dict(body,confirmRenumber=['wrong'])).status_code==409
        start.assert_not_called()
        assert client.post('/batch/apply',json=dict(body,confirmRenumber=body['ids'])).status_code==202
        start.assert_called_once()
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
        d=int(Path(r['f']['rel']).stem)
        assert [int(op[k][0]) for k in ('discnumber','disctotal','tracknumber','tracktotal')]==(
            [1,2,d,17] if d<=17 else [2,2,d-17,8])
        assert op['title']==[f'Title {d}']
        assert op['musicbrainz_albumid']==[release] and op['composer']==['One','Two']
        assert op['metadata_block_picture']==[art] and op['r128_album_gain']==['-100']
        assert op['replaygain_track_gain']==['-3 dB'] and r['audio']==r['sig']
    job['phase']='apply'
    b.commit_changes(job,rows,{},entry)
    with patch.object(b.jelly,'enabled',return_value=True),patch.object(b.jelly,'notify') as notify,patch.object(lib,'refresh',side_effect=AssertionError):
        b.notify(job)
        assert len(notify.call_args.args[0])==25
    assert next(iter(lib.albums.values()))['exact']
    b.publish_one(job,entry,True)
    assert all(m.digest(p)==h for p,h in hashes.items())
    print('Renumérotation 17+8, index ciblé, notification et restauration OK')

    # Reverse layout. Confirming the audio must keep both sets of tags untouched.
    for d in range(1,26):
        fl=FLAC(m.ARCHIVE/f'{d}.flac')
        op=OggOpus(m.LIBRARY/f'{d}.opus')
        for field in ('discnumber','disctotal','tracknumber','tracktotal'):
            fl[field],op[field]=op[field],fl[field]
        fl.save()
        op.save()
    lib.refresh()
    a,=lib.albums.values()
    assert a['audioVersion'] and not a['audioConfirmed']
    hashes={p:m.digest(p) for root in (m.ARCHIVE,m.LIBRARY) for p in root.iterdir()}
    audio.catalog.approve(a,a['audioVersion'],True)
    lib.refresh()
    a,=lib.albums.values()
    assert a['audioConfirmed'] and not a['issue'] and audio.harmonization(a)[0]=='blocked'
    assert all(m.digest(p)==h for p,h in hashes.items())
    audio.catalog.approve(a,a['audioVersion'],False)
    lib.refresh()
    a,=lib.albums.values()
    # Numbering alone must preserve even the original release track IDs, credits and cover.
    job=b.create([a['id']],dict(ops=['numbering'],force=False,threshold=192))
    entry=job['entries'][0]
    originals={p:audio.values(OggOpus(p)) for p in m.LIBRARY.iterdir()}
    with patch.object(b,'progress',lambda _:None):
        b.simulate_one(job,entry,a,{})
    assert entry['numberingOnly'] and entry['changed']==25 and not entry['encoded']
    assert all(m.digest(p)==h for p,h in hashes.items())
    rows=b.publish_one(job,entry)
    for r in rows:
        path=m.LIBRARY/r['f']['rel']
        tags=audio.values(OggOpus(path))
        assert tags=={**originals[path],'discnumber':['1'],'disctotal':['1'],
                      'tracknumber':[path.stem],'tracktotal':['25']}
        assert tags['musicbrainz_albumid']==[old] and r['sig']==r['audio']
    job.update(phase='apply',status='done')
    lib.refresh()
    app2=Flask(__name__)
    app2.register_blueprint(lib.bp)
    with patch.object(b,'active',job):
        client=app2.test_client()
        match=b.numbering_matches(job)[a['id']]
        url='/collection/confirm-audio/'+a['id']
        body=dict(enable=True,confirm=True,numberingJob=job['id'],version=match['version'])
        for bad in (dict(body,version='old'),dict(body,numberingJob='stale'),dict(body,confirm=False)):
            assert client.post(url,json=bad).status_code in (400,409)
        assert not match['confirmed']
        assert client.post(url,json=body).status_code==204
        assert b.numbering_matches(job)[a['id']]['confirmed']
    b.publish_one(job,entry,True)
    assert all(m.digest(p)==h for p,h in hashes.items())
    lib.refresh()
    assert not next(iter(lib.albums.values()))['audioConfirmed']
    a,=lib.albums.values()
    print('Numérotation seule, tags, audio et restauration OK')
    job=b.create([a['id']],dict(ops=['harmonize'],force=False,threshold=192))
    entry=job['entries'][0]
    with patch.object(b,'progress',lambda _:None):
        b.simulate_one(job,entry,a,{})
    assert entry['opusDiscSizes']==[17,8] and entry['discSizes']==[25] and not entry['encoded']
    assert all(m.digest(p)==h for p,h in hashes.items())
    rows=b.publish_one(job,entry)
    assert len(rows)==25
    for r in rows:
        op=OggOpus(m.LIBRARY/r['f']['rel'])
        d=int(Path(r['f']['rel']).stem)
        assert [int(op[k][0]) for k in ('discnumber','disctotal','tracknumber','tracktotal')]==[1,1,d,25]
        assert op['musicbrainz_albumid']==[release] and r['audio']==r['sig']
    b.publish_one(job,entry,True)
    assert all(m.digest(p)==h for p,h in hashes.items())
    print('Confirmation, retrait, renumérotation 17+8 vers 25 et restauration OK')
