from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch,Mock
import os
import shutil
import json
import uuid
import pipeline as m
import catalog as c
import maintenance as mt
import jelly
import session_fixture
import server as s
import library_ui as ui
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

with TemporaryDirectory() as t:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(t)/name)
        (Path(t)/name).mkdir()
    rid=str(uuid.uuid4())
    src=m.ARCHIVE/'Ancien dossier'
    src.mkdir()
    for i in [1,2]:
        path=src/f'{i}.flac'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f"aevalsrc=0.3*sin(6.283*t*(200+{i}*20+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=13:s=48000",'-ac','2',path])
        a=FLAC(path)
        a.update(dict(title=f'Song {i}',artist='Test',album='Album',tracknumber=str(i),tracktotal='2',
                      musicbrainz_albumid=rid,musicbrainz_trackid=str(uuid.uuid4()),originaldate='2001'))
        a.save()
    def scan():
        ui.refresh()
        return next(iter(ui.albums.values()))
    album=scan()
    assert album['flac']==2 and not album['issue'],album
    job=mt.stage(album,'opus',None,print)
    paths=mt.publish(job)
    album=scan()
    print(album['formats'])
    assert album['opus']==2 and album['exact'] and not album['issue'],album
    # A distinct FLAC release must produce a separate folder even at identical positions.
    import trash
    alternate=str(uuid.uuid4())
    for p in paths:
        tags=OggOpus(p)
        tags['musicbrainz_albumid']=alternate
        tags.save()
    scan()
    combined=dict(album,files=list(ui.data['files'].values()))
    before=[m.digest(p) for p in paths]
    choice=dict(version=trash.version(combined),release=rid)
    def reject(fn):
        try:
            fn()
        except ValueError:
            return
        raise AssertionError('unsafe preview allowed')
    reject(lambda: mt.separate_source(combined,ui.data,dict(choice,version='expired')))
    reject(lambda: mt.separate_source(combined,ui.data,dict(choice,release=alternate)))
    extra=mt.stage(combined,'opus',choice,print,index=ui.data)
    assert all(r['target'] is None for r in extra['items'])
    new=m.LIBRARY/extra['separate']['folder']
    new.mkdir()
    reject(lambda: mt.publish(extra,album=combined,index=ui.data))
    new.rmdir()
    created=mt.publish(extra,album=combined,index=ui.data)
    assert len(created)==2 and all(p.parent==new for p in created)
    assert [m.digest(p) for p in paths]==before
    scan()
    assert not mt.separate_options(combined,ui.data)
    fresh=next(a for a in ui.albums.values() if any(f['rel']==str(created[0].relative_to(m.LIBRARY)) for f in a['files']))
    ids=[f['id'] for f in fresh['files'] if f['root']=='library' and f['release']==rid]
    assert len(ids)==2
    original={p:m.digest(p) for p in [*src.glob('*.flac'),*created]}
    removed=trash.put(fresh,dict(files=ids,version=trash.version(fresh)),print)
    assert set(removed)==set(created)
    assert all(p.exists() and m.digest(p)==digest for p,digest in original.items() if p.suffix=='.flac')
    assert not any(p.exists() for p in created) and [m.digest(p) for p in paths]==before
    trash.restore(next(trash.root().iterdir()).name,print)
    assert all(m.digest(p)==digest for p,digest in original.items())
    shutil.rmtree(new)
    for p in paths:
        tags=OggOpus(p)
        tags['musicbrainz_albumid']=rid
        tags.save()
    album=scan()
    import listen_services, listen_history
    archive=next(f['id'] for f in album['files'] if f['root']=='archive' and f['n']==1)
    opus=next(f['id'] for f in album['files'] if f['root']=='library' and f['n']==1)
    assert listen_history.track(archive)['fileId']==archive
    assert listen_services.jellyfin_file(archive,{'files':{opus:{'itemId':'test'}}})==opus
    old=m.digest(paths[0])
    job=mt.stage(album,'opus',None,print)
    mt.publish(job)
    assert m.digest(m.STATE/'backups'/job['id']/'0.opus')==old
    album=scan()
    job=mt.stage(album,'opus',None,print)
    a=OggOpus(paths[0])
    a['musicbrainz_trackid']=str(uuid.uuid4())
    a.save()
    try:
        mt.publish(job)
        assert False
    except ValueError:
        pass
    assert scan()['issue']
    with patch.dict(os.environ,JELLYFIN_API_KEY='test',JELLYFIN_URL='http://jellyfin:8096'),patch('jelly.requests.post',side_effect=[Mock(status_code=503),Mock(status_code=204)]) as post:
        jelly.notify(paths,'Created')
        assert jelly.status()['pending']==1
        jelly.retry()
        assert jelly.status()['pending']==0
        assert post.call_args.kwargs['json']['Updates'][0]['Path']=='/data/music/Test/Album/01 - Song 1.opus'
    s.password=b'example'
    client=s.app.test_client()
    auth=('admin','example')
    assert client.get('/library').status_code==401
    assert client.get('/collection',auth=auth).json['files']==4
    assert client.get('/collection?locate='+album['cover'],auth=auth).json['located']==album['id']
    assert client.get('/collection?locate=unknown',auth=auth).json['located'] is None
    assert client.get('/collection/tags/'+album['cover'],auth=auth).json['album']==['Album']
    assert client.post('/collection/scan/all',auth=auth).status_code==403
    print('Catalogue, publication, sauvegarde, conflit et notification Jellyfin OK')

    shutil.rmtree(m.STATE/'preview')
    # A different edition must be approved explicitly, without copying FLAC tags.
    other=str(uuid.uuid4())
    for path in paths:
        a=OggOpus(path)
        a['musicbrainz_albumid']=other
        a['title']='New '+path.name[:2]
        a.save()
    album=scan()
    assert album['match'] and album['issue'] and album['audioVersion'],album
    def approve(version,enable=True):
        return client.post('/collection/confirm-audio/'+album['id'],auth=auth,headers={'X-SupraBox':s.token},
                           json=dict(version=version,confirm=True,enable=enable)).status_code
    assert approve('stale')==409
    assert approve(album['audioVersion'])==204
    album=scan()
    assert album['audioConfirmed'] and not album['issue']
    job=mt.stage(album,'opus',None,print)
    for row in job['items']:
        op=OggOpus(m.STATE/'preview'/row['file'])
        assert op['musicbrainz_albumid']==[other] and op['title'][0].startswith('New ')
    shutil.rmtree(m.STATE/'preview')
    assert approve(album['audioVersion'],False)==204 and scan()['issue']
    assert approve(album['audioVersion'])==204
    import batch_audio
    with TemporaryDirectory() as work:
        options=dict(ops=['encode'],threshold=320,includeShort=True,force=True)
        with patch.object(m,'KBPS',96), TemporaryDirectory() as lower:
            kept,_=batch_audio.simulate(album,options,Path(lower),{},print)
            assert all(not r['encode'] and r['rate']>=96 for r in kept)
        with patch.object(m,'KBPS',320):
            rows,_=batch_audio.simulate(album,options,Path(work),{},print)
        assert all(r['source'] for r in rows) and any(r['encode'] for r in rows)
        for row in rows:
            if row['encode']:
                assert OggOpus(Path(work)/'audio'/row['file'])['musicbrainz_albumid']==[other]
    # Common edition uses the same release and recording on both sides.
    import corrections
    recs={str(i):str(uuid.uuid4()) for i in [1,2]}
    def selected(inputs,tmp,tagged,choice):
        for source in inputs.iterdir():
            out=tagged/source.name
            shutil.copyfile(source,out)
            tag=(FLAC if source.suffix=='.flac' else OggOpus)(out)
            n=tag['tracknumber'][0]
            tag.update(dict(musicbrainz_albumid=choice,musicbrainz_trackid=recs[n],title='Shared '+n))
            tag.save()
        (tmp/'distance.json').write_text(json.dumps(dict(release=choice,albumTags={},trackTags={'1':{},'2':{}})))
    def identify(inputs,tmp,files,choice):
        dest=tmp/'tags'
        dest.mkdir()
        selected(inputs,tmp,dest,choice)
        return dest,choice
    common=str(uuid.uuid4())
    before={p:m.digest(p) for p in paths+list(src.glob('*.flac'))}
    with patch('pipeline.identify',identify),patch('pipeline.beet_import',selected),patch('acoustic.verify',return_value=(False,'Divergence')):
        ui.execute('retag-both',album['id'],common)
        assert not ui.plan and not (m.STATE/'preview').exists()
    ui.state['error']=''
    with patch('pipeline.identify',identify),patch('pipeline.beet_import') as extra_lookup:
        ui.execute('retag-both',album['id'],common)
        extra_lookup.assert_not_called()
    assert ui.plan and len(ui.plan['items'])==4,ui.state
    assert all(m.digest(p)==h for p,h in before.items())
    key=ui.plan['id']
    with patch('jelly.notify') as notify, patch.object(ui,'refresh',wraps=ui.refresh) as full:
        with patch('acoustic.calculate',side_effect=AssertionError('unexpected fingerprint')):
            ui.execute('publish',key,None)
        assert ui.state['steps']
        full.assert_not_called()
        assert len(ui.albums)==1 and next(iter(ui.albums.values()))['exact']
        assert not ui.data['pending'] and not ui.data['errors']
        assert not ui.state['error'],ui.state
        assert set(notify.call_args.args[0])==set(paths)
    import performance
    history=performance.retag_history()
    assert [r['phase'] for r in history[:2]]==['apply','preview']
    assert all(r['operation']==key and r['total']>0 and r['steps'] and not r['failed'] for r in history[:2])
    assert history[2]['failed']
    assert scan()['exact']
    journal=json.loads((m.STATE/'corrections'/key/'journal.json').read_text())
    assert len(journal['items'])==4
    stamps={p:c.stamp(p) for p in before}
    with patch('pipeline.identify',identify):
        again=mt.stage_both(next(iter(ui.albums.values())),common,lambda _:None)
    assert all(r['unchanged'] for r in again['items']),again['items'][0]['changes']
    assert mt.publish(again)==[] and not (m.STATE/'corrections'/again['id']).exists()
    assert all(c.stamp(p)==stamp for p,stamp in stamps.items())
    def change_one(*args):
        dest,choice=identify(*args)
        path=next(dest.glob('*.flac'))
        track=FLAC(path)
        track['title']='Single change'
        track.save()
        return dest,choice
    with patch('pipeline.identify',change_one):
        partial=mt.stage_both(next(iter(ui.albums.values())),common,lambda _:None)
    assert sum(not row['unchanged'] for row in partial['items'])==2
    assert len(mt.publish(partial))==1
    assert sum(c.stamp(p)!=stamp for p,stamp in stamps.items())==2
    small=json.loads((m.STATE/'corrections'/partial['id']/'journal.json').read_text())
    assert len(small['items'])==2
    corrections.restore(small)
    corrections.restore(journal)
    assert all(m.digest(p)==h for p,h in before.items())
    album=scan()
    assert album['match'] and not album['audioConfirmed']
    print('Édition commune, notification et restauration des deux formats OK')
    for path in paths:
        a=OggOpus(path)
        a['musicbrainz_albumid']=rid
        a.save()
    assert not scan()['audioConfirmed']
    def fake_identify(inputs,tmp,files,choice):
        dest=tmp/'tags'
        dest.mkdir()
        for i,p in enumerate(sorted(files),1):
            new=dest/p.name
            shutil.copyfile(p,new)
            a=FLAC(new)
            a['title']='Nouveau '+str(i)
            a['musicbrainz_albumid']=rid
            a['musicbrainz_trackid']=str(uuid.uuid4())
            a.save()
        (tmp/'distance.json').write_text(json.dumps(dict(release=rid,albumTags={},trackTags={'1':{},'2':{}})))
        return dest,rid
    original=c.m.digest(src/'1.flac')
    with patch('pipeline.identify',fake_identify):
        job=mt.stage(scan(),'retag',rid,print)
    assert c.m.digest(src/'1.flac')==original and 'title' in job['items'][0]['changes']
    mt.publish(job)
    assert FLAC(src/'1.flac')['title']==['Nouveau 1']
    if job['items'][0].get('differential'):
        journal=json.loads((m.STATE/'corrections'/job['id']/'journal.json').read_text())
        assert journal['items'][0]['old']==original and journal['status']=='applied'
    else:
        assert c.m.digest(m.STATE/'backups'/job['id']/'0.flac')==original
    mp3=m.LIBRARY/'single.mp3'
    m.run(['ffmpeg','-loglevel','error','-i',src/'1.flac','-map_metadata','-1','-id3v2_version','0',mp3])
    scan()
    assert any('MP3' in a['formats'] for a in ui.albums.values()),ui.data['errors']
    print('Retag simulé, vérification des FLAC, conservation des originaux et MP3 sans tags OK')
    assert not (m.ARCHIVE/'suprabox').exists()
    relocated=m.ARCHIVE/'artiste'/'disque'
    relocated.parent.mkdir()
    src.rename(relocated)
    scan()
    a=next(x for x in ui.albums.values() if x['flac'])
    assert a['flac']==2 and a['retag']
    assert client.get('/collection',auth=auth).json['sources']=={'archive':2,'library':0}
    assert [f['root'] for f in a['files'] if f['codec']=='FLAC']==['archive','archive']
    with patch('pipeline.identify',fake_identify):
        job=mt.stage(a,'retag',rid,print)
    try:
        mt.publish(dict(job,layout=None))
        assert False
    except ValueError:
        pass
    assert mt.publish(job)[0].parent==relocated
    def flags(codec,kbps,rate=44100,bits=16,channels=2):
        return c.quality_flags(dict(codec=codec,kbps=kbps,rate=rate,bits=bits,channels=channels))
    assert flags('FLAC',110)==[] and flags('Opus',256)==[]
    assert flags('MP3',128)==['low'] and flags('Opus',127)==['low']
    assert flags('MP3',192)==['low'] and flags('MP3',256)==[] and flags('MP3',0)==[]
    assert flags('Opus',128)==['low'] and flags('Opus',192)==[]
    assert flags('FLAC',192,32000,12,1)==['rate','bits','mono']
    import errno
    def partial_copy(fd,out,length):
        if os.lseek(fd,0,os.SEEK_CUR):
            raise OSError(errno.EXDEV,'cross-device')
        return os.write(out,os.read(fd,19))
    with patch.object(os,'copy_file_range',partial_copy,create=True):
        mt.copy_staged(mp3,m.STATE/'copy-test')
        assert m.digest(mp3)==m.digest(m.STATE/'copy-test')
    print('Archive unique, refus des anciens aperçus, retag et filtres OK')
