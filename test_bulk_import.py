"""Loose FLACs, recovery and local grouping. No online metadata queries."""
from pathlib import Path
import tempfile
import uuid
from mutagen.flac import FLAC
import pipeline as m
import bulk_import as bulk
import session_fixture
import server as s

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,root/k)
        (root/k).mkdir()
    s.delay=0
    s.password=b'demo'
    s.init()
    client=s.app.test_client()
    auth=('admin','demo')
    seed=root/'blank.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=duration=3','-ac','2',seed])
    def add(i,album='Example',total=22,**kw):
        path=m.INBOX/f'{album}-{i}.flac'
        path.write_bytes(seed.read_bytes())
        a=FLAC(path)
        a.update(dict(artist=str(i),albumartist='Compilation',album=album,title=str(i),
                      date='2014',tracknumber=f'{i}/{total}'))
        a.update(kw)
        a.save()
        return path
    def active():
        return [j for j in s.jobs() if not j.get('absorbed')]
    def move(j,dest,csrf=True):
        return client.post('/import/bulk/'+j['id'],auth=auth,headers={'X-SupraBox':s.token} if csrf else {},
            json=dict(index=0,version=j['bulk']['version'],action='move',
                      target=dest['id'] if dest else 'separate',targetVersion=dest['bulk']['version'] if dest else '')).status_code
    for i in range(1,22):
        p=add(i)
        s.save(dict(id=uuid.uuid4().hex,name=p.name,stamp=m.stamp(p),status='error' if i<17 else 'queued'))
    assert not s.step()
    s.scan()
    j,=active()
    assert j['count']==21 and j['bulk']['missing']==['22'] and j['status']=='waiting'
    public,=client.get('/api',auth=auth).json['jobs']
    assert public['bulk']['editable'] and 'stamp' not in public['bulk']['tracks'][0]
    s.delay=180
    p=add(22)
    p.with_suffix('.lrc').write_text('test')
    original=p.read_bytes()
    s.scan()
    s.scan()
    full,=active()
    assert full['id']==j['id'] and full['bulk']['kind']=='complete' and full['status']=='waiting'
    stage=m.source_folder(m.job_source(full),root/'stage')
    assert FLAC(stage/p.name)['tracknumber']==['22'] and p.read_bytes()==original
    assert (stage/p.with_suffix('.lrc').name).read_text()=='test'
    from unittest.mock import patch
    with patch('editions.candidates',return_value={'rows':[dict(tracks=22,date=''),dict(tracks=21,date='')]}):
        result=client.post('/import/editions/'+j['id'],auth=auth,headers={'X-SupraBox':s.token})
        assert result.status_code==200 and result.json['rows'][0]['tracks']==22, result.status_code
    assert move(j,None)==409 and move(full,None,False) in (400,403)
    assert move(full,None)==204
    s.scan()
    one,rest=sorted(active(),key=lambda x:x['count'])
    assert one['count']==1 and rest['count']==21
    assert move(one,rest)==204
    s.delay=0
    s.scan()
    full,=active()
    assert full['status']=='queued'
    s.save(full,status='review',hashes={'a':'x'})
    s.scan()
    assert len(active())==1 and move(full,None)==409
    s.delay=180
    for i in (1,2):
        add(i,'Other',2,musicbrainz_albumid=str(uuid.uuid4()))
    s.scan()
    x,y=[j for j in active() if j['album']=='Other']
    assert move(x,y)==409
    a,b=full['bulk']['tracks'][:2]
    assert bulk.assess([a,a])['kind']=='uncertain'
    assert bulk.assess([dict(a,total=1,discs=2),dict(b,n=1,total=1,d=2,discs=2)])['kind']=='complete'
    assert bulk.assess([dict(a,total=0)])['kind']=='uncertain'
    print('Loose FLAC recovery, late tracks, edits, staging, editions and multidisc OK')
    rid=str(uuid.uuid4())
    for i in [1,2]:
        m.run(['ffmpeg','-y','-loglevel','error','-f','lavfi','-i',f'sine=frequency={330*i}:duration=3','-ac','2',seed])
        path=add(i,'Ready',2,musicbrainz_albumid=rid,musicbrainz_trackid=str(uuid.uuid4()))
    m.AUTO=True
    s.delay=0
    s.scan()
    assert s.step()
    ready=next(j for j in active() if j.get('bulk',{}).get('tracks',[{}])[0].get('album')=='Ready')
    assert ready['status']=='review', (ready['status'],ready['phase'])
    assert m.enrich(ready)['comparison']
    print('Tagged album ready for manual validation')

    assert client.post('/action/choose/'+x['id'],auth=auth,headers={'X-SupraBox':s.token},
                       data={'release':rid,'bulkVersion':'stale'}).status_code==409
    assert client.post('/action/choose/'+x['id'],auth=auth,headers={'X-SupraBox':s.token},
                       data={'release':rid,'bulkVersion':x['bulk']['version']}).status_code==204
    assert s.job_by_id(x['id'])['choice']==rid
