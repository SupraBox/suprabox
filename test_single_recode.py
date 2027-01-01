import time
import tempfile
from pathlib import Path
from unittest.mock import patch
import uuid
import batch as b
import batch_audio as audio
import session_fixture
import server as s
import library_ui as lib
import pipeline as m
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
from PIL import Image
import base64

with tempfile.TemporaryDirectory() as t:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(t)/name)
        (Path(t)/name).mkdir()
    rid=str(uuid.uuid4())
    Image.new('RGB',(90,90),'green').save(m.ARCHIVE/'cover.png')
    hashes={}
    for i,rate in enumerate([256,256],1):
        p=m.ARCHIVE/f'{i}.flac'
        op=m.LIBRARY/f'{i}.opus'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f"aevalsrc=0.3*sin(6.283*t*(200+{i}*20+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=34:s=48000",'-ac','2',p])
        ref=FLAC(p)
        ref.update(dict(artist='Artist',title=f'Track {i}',album='Album',tracknumber=str(i),tracktotal='2',musicbrainz_releasetrackid=str(uuid.uuid4()),
                        musicbrainz_albumid=rid,musicbrainz_trackid=str(uuid.uuid4()),originaldate='2001-01-01'))
        ref.save()
        m.run(['ffmpeg','-loglevel','error','-i',p,'-t','34' if i==1 else '20','-c:a','libopus','-vbr','off','-b:a',f'{rate}k',op])
        track=OggOpus(op)
        track['merchant']='unused'
        track['lyrics']='demo'
        track['metadata_block_picture']=base64.b64encode(m.art(m.ARCHIVE,m.ARCHIVE,ref).write()).decode()
        track.save()
        hashes[op]=(m.digest(op),audio.stream(op)[0])
    masters={p:m.digest(p) for p in m.ARCHIVE.glob('*.flac')}
    lib.refresh()
    b.init()
    s.password=b'example'
    client=s.app.test_client()
    auth=('admin','example')
    headers={'X-SupraBox':s.token}
    def post(action,code=202,**args):
        r=client.post('/batch/'+action,json=args,auth=auth,headers=headers)
        assert r.status_code==code,(action,r.status_code)
        until=time.monotonic()+60
        while b.running and time.monotonic()<until:
            time.sleep(.01)
        assert not b.running
    assert client.get('/batch').status_code==401
    assert client.post('/batch/simulate',auth=auth,json={}).status_code==403
    ids=list(lib.albums)
    assert len(ids)==1
    import trash
    album=lib.albums[ids[0]]
    fid=next(f['id'] for f in album['files'] if f['codec']=='Opus' and f['n']==2)
    version=trash.version(album)
    args=dict(ids=ids,ops=['encode'],threshold=192,singleOpus=fid,version=version)
    post('simulate',409,**dict(args,version='stale'))
    post('simulate',409,**dict(args,ops=['encode','clean']))
    post('simulate',400,**dict(args,singleOpus='invalid'))
    opus,source=audio.single_source(album,fid)
    assert audio.target(opus,[source]) is None
    with patch.dict(source,recording=str(uuid.uuid4())):
        post('simulate',400,**args)
    with patch('acoustic.compare',return_value=('ok',90)):
        try:
            audio.check_single(opus,source)
        except ValueError as exc:
            assert 'insuffisante' in str(exc)
        else:
            raise AssertionError('Empreinte trop faible acceptée')
    plan=dict(name='Another album',items=[{}],id='other',album=ids[0],kind='opus')
    with patch.object(lib,'plan',plan):
        r=client.post('/batch/simulate',auth=auth,headers=headers,json=args)
        assert r.status_code==409 and r.json['conflict']=='preview'
    with patch('jelly.notify'):
        post('simulate',**args)
        job=b.active
        assert job['status']=='review' and job['entries'][0]['encoded']==1,job['entries']
        assert all(m.digest(p)==old for p,(old,_) in hashes.items())
        r=client.post('/batch/simulate',auth=auth,headers=headers,json=args)
        assert r.status_code==409 and r.json['conflict']=='batch'
        with patch.object(lib,'plan',plan):
            info=client.get('/batch',auth=auth).json['libraryPreview']
            assert info['artist']==album['artist'] and info['id']=='other' and info['count']==1
            assert client.get('/collection/preview',auth=auth).json['batchPending'] is True
            post('apply',409,id=job['id'],ids=ids,confirmSingle=fid)
            r=client.post('/collection/publish/other',auth=auth,headers=headers)
            assert r.status_code==409 and r.json['conflict']=='batch'
            assert job['status']=='review' and lib.plan is plan
        # Existing beta.8 conflict: a new album prepared before a different track repair.
        folder=m.ARCHIVE/'Other'
        folder.mkdir()
        path=folder/'1.flac'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=770:duration=14:sample_rate=48000','-ac','2',path])
        track=FLAC(path)
        track.update(dict(artist='Other',album='Second',title='Another track',tracknumber='1',tracktotal='1',
                          musicbrainz_albumid=str(uuid.uuid4()),musicbrainz_trackid=str(uuid.uuid4()),date='2024'))
        track.save()
        lib.refresh()
        other=next(a for a in lib.albums.values() if a['artist']=='Other')
        lib.plan=prepared=lib.maintenance.stage(other,'opus',None,print)
        assert b.independent_opus(job,prepared)
        for override in [dict(album=ids[0]),dict(verified=False),dict(kind='retag'),dict(items=[]),
                         dict(items=[dict(prepared['items'][0],rel='2.opus')]),
                         dict(items=[dict(prepared['items'][0],target=opus)])]:
            assert not b.independent_opus(job,dict(prepared,**override))
        assert not b.independent_opus(dict(job,status='paused'),prepared)
        assert client.get('/batch',auth=auth).json['independentPreview']
        assert not client.get('/collection/preview',auth=auth).json['batchPending']
        with patch.object(b,'running',True):
            assert client.post('/collection/publish/'+prepared['id'],auth=auth,headers=headers).status_code==409
        assert client.post('/collection/publish/'+prepared['id'],auth=auth,headers=headers).status_code==202
        until=time.monotonic()+60
        while lib.state['busy'] and time.monotonic()<until:
            time.sleep(.01)
        assert not lib.state['busy'] and not lib.state['error'] and lib.plan is None,lib.state
        assert m.digest(m.LIBRARY/prepared['items'][0]['rel'])==prepared['items'][0]['hash']
        assert b.active is job and job['status']=='review'
        assert all(m.digest(p)==old for p,(old,_) in hashes.items())
        post('apply',409,id=job['id'],ids=ids)
        post('apply',id=job['id'],ids=ids,confirmSingle=fid)
        assert job['entries'][0]['status']=='applied',job['entries']
        assert abs(OggOpus(m.LIBRARY/'2.opus').info.length-34)<.1
        assert audio.stream(m.LIBRARY/'1.opus')[0]==hashes[m.LIBRARY/'1.opus'][1]
        post('restore',id=job['id'],ids=ids)
        assert all(m.digest(p)==old for p,(old,_) in hashes.items())
        assert all(m.digest(p)==old for p,old in masters.items())
        print('Réencodage ciblé, contrôle de version, confirmation et restauration OK')
        # Simulate a decodable seven-second fragment, with and without forged matching tags.
        path=m.LIBRARY/'2.opus'
        for same in (False,True):
            source=m.ARCHIVE/('2.flac' if same else '1.flac')
            m.run(['ffmpeg','-y','-loglevel','error','-i',source,'-t','7.059','-c:a','libopus','-b:a','256k',path])
            tag=OggOpus(path)
            tag.update(dict(FLAC(m.ARCHIVE/'2.flac')))
            tag.save()
            before=m.digest(path)
            lib.refresh()
            args['version']=trash.version(lib.albums[ids[0]])
            post('recode',400,**args)
            post('recode',confirmSingle=fid,**args)
            job=b.active
            outcome=client.get('/batch?single='+job['id'],auth=auth).json
            if not same:
                assert outcome['status']=='discarded' and m.digest(path)==before,outcome
                continue
            assert outcome['result']=='applied' and job['status']=='done',outcome
            assert abs(OggOpus(path).info.length-34)<.1
            assert lib.data['files'][fid]['seconds']>33
            assert audio.stream(m.LIBRARY/'1.opus')[0]==hashes[m.LIBRARY/'1.opus'][1]
            assert OggOpus(path)['replaygain_album_gain']==OggOpus(m.LIBRARY/'1.opus')['replaygain_album_gain']
            post('restore',id=job['id'],ids=ids)
            assert m.digest(path)==before
        print('Extrait court, refus audio différent, réparation directe, gain et restauration OK')

    # Same release plus an untagged bonus track. Never use that extra FLAC.
    import maintenance as mt
    lib.refresh()
    album=lib.albums[ids[0]]
    bonus=dict(next(f for f in album['files'] if f['codec']=='FLAC'),id='bonus',release='',n=3,title='Bonus')
    album=dict(album,files=album['files']+[bonus],exact=False,issue='Inconsistent total')
    spec=mt.replacement_spec(album,lib.data)
    assert spec['count']==2 and spec['excluded']==['Bonus']
    assert not mt.replacement_spec(album,dict(lib.data,partial=True))
    selected,master=audio.single_source(album,fid)
    with patch.dict(master,trackid=str(uuid.uuid4())):
        assert not mt.replacement_spec(album,lib.data)
    with patch('acoustic.verify',side_effect=AssertionError('old audio compared')):
        preview=mt.stage(album,'opus',dict(spec,replace=True),print,index=lib.data)
    assert not any(i['source']['id']=='bonus' for i in preview['items'])
    assert m.digest(path)==before
    with patch.dict(album,files=album['files'][:-1]):
        try:
            mt.publish(preview,album=album,index=lib.data)
        except ValueError:
            pass
        else:
            raise AssertionError('stale preview accepted')
    mt.publish(preview,album=album,index=lib.data)
    assert abs(OggOpus(path).info.length-34)<.1
    assert any(m.digest(p)==before for p in (m.STATE/'backups'/preview['id']).glob('*.opus'))
    print('Réencodage forcé, exclusion du bonus, version et sauvegarde OK')
