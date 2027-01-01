import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch
import batch as b
import library_ui as lib
import pipeline as m
import preferences
import session_fixture
import server as s

def until(condition):
    deadline=time.monotonic()+15
    while not condition():
        assert time.monotonic()<deadline
        time.sleep(.01)

def stopped():
    until(lambda: not b.running)

with tempfile.TemporaryDirectory() as tmp:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(tmp)/name)
        (Path(tmp)/name).mkdir()
    b.init()
    s.password=b'example'
    client=s.app.test_client()
    auth=('admin','example')
    def post(action):
        assert client.post('/batch/'+action,json={'id':b.active['id']},auth=auth,
                           headers={'X-SupraBox':s.token}).status_code==202
    ids=[f'{i:032x}' for i in range(204)]
    lib.albums={k:dict(id=k,artist='Artist',album=str(i),opus=1,files=[]) for i,k in enumerate(ids)}
    opts=dict(ops=['year'],threshold=192,force=False,includeShort=False)
    started=[threading.Event() for _ in range(7)]
    release=[threading.Event() for _ in started]
    seen=[]
    def record(job,entry,album,ledger):
        seen.append(int(entry['album']))
        entry.update(status='unchanged',changed=0)
    def slow(job,entry,album,ledger):
        i=int(entry['album'])
        b.progress('Piste '+str(i))
        started[i].set()
        assert release[i].wait(12)
        record(job,entry,album,ledger)
    with patch.object(b,'simulate_one',slow):
        job=b.create(ids[:7],opts)
        b.start(job,'simulate')
        assert all(t.wait(5) for t in started[:3])
        state=client.get('/batch',auth=auth).json
        small=client.get('/batch?summary=1',auth=auth).json
        assert small['active']==3 and small['job']==dict(status='simulate',cursor=0,total=7)
        assert state['workers']==len(state['activeAlbums'])==3 and state['eta'] is None
        release[2].set()
        assert started[3].wait(5)
        snapshot=b.load(b.root(job)/'job.json')
        assert snapshot['finished']==[2] and snapshot['cursor']==1
        assert client.get('/batch',auth=auth).json['eta']>0
        post('pause')
        for event in release:
            event.set()
        stopped()
        assert job['status']=='paused' and job['cursor']==4 and sorted(seen)==list(range(4))
    with patch.object(b,'simulate_one',record),patch.dict(preferences.overrides,MAINTENANCE_AUTO_RESUME=True,MAINTENANCE_WORKERS=2):
        b.init()
        assert not b.running and b.active['status']=='paused'
        job.update(status='simulate',pauseRequested=True)
        b.save(job)
        b.init()
        assert not b.running and b.active['status']=='paused'
        seen.clear()
        b.save(snapshot)
        b.init()
        stopped()
        assert b.capacity==2 and b.active['status']=='review' and sorted(seen)==[0,1,3,4,5,6]
        for phase in ('apply','restore'):
            snapshot.update(status=phase,phase=phase)
            b.save(snapshot)
            b.init()
            assert not b.running and b.active['status']=='paused'
    with patch.object(b,'simulate_one',record):
        seen.clear()
        legacy=b.create(ids,opts)
        legacy.update(cursor=65)
        for e in legacy['entries'][:65]:
            e.update(status='unchanged',changed=0)
        b.save(legacy)
        b.init()
        assert b.active['status']=='paused'
        post('resume')
        stopped()
        assert b.active['status']=='review' and sorted(seen)==list(range(65,204))
    m.TARGET='direct'
    for k in ids[:3]:
        path=m.LIBRARY/(k+'.opus')
        path.write_bytes(b'old')
        lib.albums[k]['files']=[dict(root='library',codec='Opus',rel=path.name,id=k,stamp=b.catalog.stamp(path))]
    job=b.create(ids[:3],opts)
    for e in job['entries']:
        e.update(status='ready',changed=1)
        f=lib.albums[e['id']]['files'][0]
        folder=b.root(job)/e['id']
        (folder/'audio').mkdir(parents=True)
        new=folder/'audio'/'0.opus'
        new.write_bytes(b'new')
        b.write(folder/'rows.json',[dict(f=f,encode=False,source=None,old=m.digest(m.LIBRARY/f['rel']),
            new=m.digest(new),size=3,previous=None,file=new.name,audio='sig')])
    with patch.object(b,'notify'):
        for phase,data,count in [('apply',b'new',3),('restore',b'old',0)]:
            b.start(job,phase)
            stopped()
            assert job['status']=='done' and all((m.LIBRARY/(k+'.opus')).read_bytes()==data for k in ids[:3]),job
            assert len(b.load(b.base()/'ledger.json'))==count
    print('Parallélisme, pause, reprise hors ordre, migration 65/204, application et restauration OK')
