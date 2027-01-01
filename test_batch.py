import os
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
from mutagen.flac import Picture
import base64

with tempfile.TemporaryDirectory() as t:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(t)/name)
        (Path(t)/name).mkdir()
    rid=str(uuid.uuid4())
    Image.new('RGB',(90,90),'green').save(m.ARCHIVE/'cover.png')
    hashes={}
    for i,rate in enumerate([96,256,96,96],1):
        p=m.ARCHIVE/f'{i}.flac'
        op=m.LIBRARY/f'{i}.opus'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f"aevalsrc=0.3*sin(6.283*t*(200+{i}*20+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=13:s=48000",'-ac','2',p])
        ref=FLAC(p)
        ref.update(dict(artist='Artist',title=f'Track {i}',album='Album',tracknumber=str(i),tracktotal='4',
                        musicbrainz_albumid=rid,musicbrainz_trackid=str(uuid.uuid4()),originaldate='2001-01-01'))
        ref.save()
        m.run(['ffmpeg','-loglevel','error','-i',p,'-c:a','libopus','-vbr','off','-b:a',f'{rate}k',op])
        track=OggOpus(op)
        track['merchant']='unused'
        track['lyrics']='demo'
        if i==4:
            track['musicbrainz_trackid']=str(uuid.uuid4())
        track['metadata_block_picture']=base64.b64encode(m.art(m.ARCHIVE,m.ARCHIVE,ref).write()).decode()
        track.save()
        hashes[op]=(m.digest(op),audio.stream(op)[0])
    (m.ARCHIVE/'3.flac').unlink()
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
    with patch.dict(b.preferences.overrides,MIN_OPUS_KBPS=128):
        post('simulate',409,ids=ids,ops=['encode'],threshold=192)
        post('simulate',409,ids=ids,ops=['encode'],bitrateLimits={'Opus':192})
        post('simulate',ids=ids,ops=['encode'],includeShort=True)
        assert b.active['options']['threshold']==128 and b.active['entries'][0]['encoded']==1
        post('discard',id=b.active['id'])
    criteria=dict(ids=ids,includeShort=True,ops=['gain','clean','year','cover','encode'],threshold=192)
    with patch.dict(os.environ,JELLYFIN_API_KEY='test',JELLYFIN_URL='http://example.test'),patch('jelly.notify') as notify:
        post('apply',409,ids=ids)
        post('simulate',400,ids=ids,ops=['bad'])
        with patch('batch.writable',return_value=False):
            post('simulate',**criteria)
            job=b.active
            print(job['entries'])
            assert job['status']=='review' and job['entries'][0]['encoded']==1
            notify.assert_not_called()
            post('apply',409,id=job['id'],ids=ids)
        assert all(m.digest(p)==old for p,(old,_) in hashes.items())
        detail=client.get('/batch/'+job['id']+'/'+ids[0],auth=auth).json
        assert [x['encode'] for x in detail]==[True,False,False,False]
        assert detail[0]['changes']['originalyear'][1]=='2001'
        post('apply',id=job['id'],ids=ids)
        print(job['entries'])
        assert job['entries'][0]['status']=='applied'
        notify.assert_called_once()
        for i,(p,(_,sig)) in enumerate(hashes.items(),1):
            a=OggOpus(p)
            assert ('merchant' not in a and a['lyrics']==['demo'] and a['originalyear']==['2001'])
            assert 'replaygain_album_gain' in a and 'replaygain_track_gain' in a
            assert Picture(base64.b64decode(a['metadata_block_picture'][0])).width==1200
            assert (audio.stream(p)[0]!=sig)==(i==1)
        assert all(m.digest(p)==h for p,h in masters.items())
        post('simulate',**criteria)
        assert b.active['entries'][0]['status']=='unchanged',b.active
        post('discard',id=b.active['id'])
        post('restore',id=job['id'])
        assert b.active['entries'][0]['status']=='restored',b.active
        assert all(m.digest(p)==old for p,(old,_) in hashes.items())
        post('simulate',ids=ids,ops=['encode'],threshold=192)
        assert b.active['entries'][0]['short']==1 and b.active['entries'][0]['changed']==0
        post('discard',id=b.active['id'])
        post('simulate',ids=ids,ops=['encode'],threshold=192,includeShort=True)
        target=m.LIBRARY/'2.opus'
        a=OggOpus(target)
        a['title']='External'
        a.save()
        post('apply',id=b.active['id'],ids=ids)
        assert b.active['entries'][0]['status']=='error'
        assert OggOpus(target)['title']==['External']
        assert m.digest(m.LIBRARY/'1.opus')==hashes[m.LIBRARY/'1.opus'][0]
        print('Simulation RO, album mixte, intégrité, profil, restauration et conflit OK')
        # Create another album, then interrupt the first pass at the album boundary.
        for i in [1,2]:
            source=m.LIBRARY/f'{i}.opus'
            p=m.LIBRARY/'second'/source.name
            p.parent.mkdir(exist_ok=True)
            import shutil
            shutil.copyfile(source,p)
            a=OggOpus(p)
            a['album']='Suite'
            a['musicbrainz_albumid']='aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
            a['tracktotal']='2'
            a.save()
        lib.refresh()
        chosen=list(lib.albums)
        assert len(chosen)==2
        real_sim=b.simulate_one
        def stop_after(*args):
            real_sim(*args)
            b.pause.set()
        with patch('batch.simulate_one',stop_after),patch.dict(b.preferences.overrides,MAINTENANCE_WORKERS=1):
            post('simulate',ids=chosen,ops=['year'],threshold=192)
        assert b.active['status']=='paused' and b.active['cursor']==1,b.active
        b.active['status']='simulate'
        b.save(b.active)
        b.init()
        assert b.active['status']=='paused'
        post('resume',id=b.active['id'])
        assert b.active['status']=='review'
        b.init()
        assert b.active['status']=='review'
        picked=next(x for x in b.active['entries'] if x['album']=='Suite')
        post('apply',id=b.active['id'],ids=[picked['id']])
        assert all(e['status']==('applied' if e['id']==picked['id'] else 'excluded') for e in b.active['entries'])
        assert 'originalyear' not in OggOpus(m.LIBRARY/'1.opus')
        assert 'originalyear' in OggOpus(p)
        a=OggOpus(p)
        a['title']='Newer'
        a.save()
        post('restore',id=b.active['id'])
        assert OggOpus(p)['title']==['Newer']
        assert any(e['note'] and e['status']=='applied' for e in b.active['entries'])
        lib.refresh()
        chosen=list(lib.albums)
        post('simulate',ids=chosen,ops=['gain'],force=True)
        assert len(chosen)==2 and all(e['status']=='ready' for e in b.active['entries']),b.active['entries']
        pair=b.active['id']
        post('apply',id=pair,ids=chosen)
        assert all(e['status']=='applied' for e in b.active['entries']),b.active
        post('restore',409,id=pair,ids=[])
        post('restore',id=pair,ids=chosen[:1])
        assert [e['status'] for e in b.active['entries']]==['restored','applied']
        post('restore',409,id=pair,ids=chosen[:1])
        post('restore',id=pair)
        assert all(e['status']=='restored' for e in b.active['entries'])
        def policy(**data):
            return client.post('/api/backups',auth=auth,headers=headers,json=data).status_code
        assert policy(days=0)==400 and policy(confirm=True,days=-1)==400
        assert policy(confirm=True,days=0)==200
        assert s.backups.inventory()['days']==0
        target=dict(confirm=True,kind='maintenance',id=pair)
        with patch.object(b,'running',True):
            assert policy(**target)==409
        assert policy(**target)==204
        assert policy(**target)==409
        assert not list(b.root(b.active).glob('*/backups/*.opus'))
        assert s.backups.inventory()['bytes']>0
        assert policy(confirm=True,days=30)==200
        with patch('backups.time.time',return_value=time.time()+31*86400):
            assert s.backups.purge('expired')['bytes']==0
        assert OggOpus(p)['title']==['Newer']
        print('Interruption, reprise, redémarrage, exclusion et refus de restauration en conflit OK')
