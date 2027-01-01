"""Offline maintenance contract tests. Replace only the folder engine and Jellyfin."""
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from mutagen.oggopus import OggOpus
import batch as b
import catalog
import library_ui as lib
import pipeline as m
import session_fixture
import server


def plan(album,organize,staged):
    moves=[]
    for f in album['files']:
        if organize['scope'] not in (f['root'],'both'):
            continue
        dest='New'
        if f['id'] in staged:
            dest=OggOpus(staged[f['id']])['originalyear'][0]
        moves.append(dict(root=f['root'],source=str(Path(f['rel']).parent),dest=dest,kind='name'))
    return dict(moves=moves,blockedMoves=[],files=album['files'])


def validate(plan):
    for f in plan['files']:
        catalog.checked(f)


def move(plan,folder,expected=None):
    restore=expected is None
    pairs=[]
    for item in plan['moves']:
        root=catalog.ROOTS()[item['root']]
        src,dest=root/item['source'],root/item['dest']
        if restore:
            src,dest=dest,src
        for p in src.glob('*.opus'):
            if not restore and expected:
                assert m.digest(p)==expected[catalog.key('library/'+str(p.relative_to(root)))]
                if not (folder/'interrupt').exists():
                    (folder/'interrupt').touch()
                    raise OSError('Interruption simulée')
            pairs.append((p,dest/p.name))
        src.rename(dest)
    return pairs


engine=SimpleNamespace(plan=plan,validate=validate,apply=move,restore=move)
with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules,batch_folders=engine), \
        patch.object(b.jelly,'request_music_scan',return_value='Analyse demandée') as scan_music, patch.object(b.jelly,'enabled',return_value=True), patch.object(b.jelly,'notify') as notify:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(tmp)/name)
        getattr(m,name).mkdir()
    m.TARGET='direct'
    b.init()
    server.password=b'test'
    client=server.app.test_client()

    def post(action,code=202,**body):
        response=client.post('/batch/'+action,json=body,auth=('admin','test'),headers={'X-SupraBox':server.token})
        assert response.status_code==code,(action,response.status_code,response.data[:200])
        until=time.monotonic()+15
        while b.running and time.monotonic()<until:
            time.sleep(.01)
        assert not b.running
        return b.active

    def fixture(root,name,ext):
        p=root/name/('01.'+ext)
        p.parent.mkdir()
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','anullsrc=d=2', '-metadata','artist=Exemple',
               '-metadata','album='+name,'-metadata','tracknumber=1','-metadata','originaldate=2001-01-01',p])
        return p

    opus=fixture(m.LIBRARY,'Old','opus')
    old=m.digest(opus)
    lib.refresh()
    aid,=lib.albums
    options=dict(scope='both',kinds=['name'])
    post('simulate',400,ids=[aid],organize=dict(scope='bad',kinds=['name']))
    job=post('simulate',ids=[aid],ops=['year'],organize=options)
    entry,=job['entries']
    assert entry['changed']==1 and entry['moves'][0]['dest']=='2001',entry
    assert m.digest(opus)==old
    jid=job['id']
    post('select',204,id=jid,ids=[aid])
    b.init()
    assert b.active['selectedIds']==[aid]
    job=post('apply',id=jid,ids=[aid])
    assert job['status']=='paused' and m.digest(opus)!=old,job
    b.init()
    with patch.object(b,'publish_audio',side_effect=AssertionError('Audio réappliqué')):
        job=post('resume',id=jid)
    moved=m.LIBRARY/'2001'/opus.name
    assert job['status']=='done' and moved.exists() and not opus.exists(),job
    assert [c.args[1] for c in notify.call_args_list]==['Deleted','Created']
    assert scan_music.call_count==1
    assert catalog.key('library/2001/01.opus') in b.load(b.base()/'ledger.json')
    job=post('restore',id=jid)
    assert job['entries'][0]['status']=='restored' and m.digest(opus)==old,job
    assert not b.load(b.base()/'ledger.json')
    assert [c.args[1] for c in notify.call_args_list]==['Deleted','Created']*2

    files=[fixture(m.ARCHIVE,n,'flac') for n in ('A','B')]
    lib.refresh()
    ids=[k for k,a in lib.albums.items() if a['flac']]
    assert len(ids)==2
    job=post('simulate',ids=ids,organize=options)
    jid=job['id']
    post('apply',409,id=jid,ids=ids)
    job=post('apply',id=jid,ids=ids[:1])
    assert [e['status'] for e in job['entries']]==['applied','excluded'],job
    assert sum(p.exists() for p in files)==1
    post('restore',id=jid)
    assert all(p.exists() for p in files) and notify.call_count==4 and scan_music.call_count==2
    job=post('simulate',ids=ids[:1],organize=options)
    (b.root(job)/ids[0]/'folders.json').write_text('{}')
    job=post('apply',id=job['id'],ids=ids[:1])
    assert job['entries'][0]['status']=='error' and all(p.exists() for p in files)
    print('Maintenance commune, reprise, restauration, collisions et signatures OK')
