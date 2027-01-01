"""Exercise the actual batch and folder engines together, including rollback."""
import tempfile
import time
from pathlib import Path
from unittest.mock import patch
import batch as b
import library_ui as lib
import pipeline as m
import session_fixture
import server

with tempfile.TemporaryDirectory() as tmp, \
        patch.object(b.jelly,'enabled',return_value=True), patch.object(b.jelly,'notify') as notify:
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
    options=dict(scope='both',kinds=['tree'])

    job=post('simulate',ids=[aid],ops=['year'],organize=options)
    entry,=job['entries']
    assert entry['changed']==1 and entry['moves'][0]['dest']=='Exemple/Old',entry
    assert m.digest(opus)==old
    def status():
        return client.get('/batch',auth=('admin','test')).get_json()

    assert not status()['rulesChanged']
    with patch.dict(b.audio.tags.policy,{'genre':'changed'}):
        assert status()['rulesChanged']
        post('apply',409,id=job['id'],ids=[aid])
        assert job['status']=='review' and m.digest(opus)==old
    # The rules can also change after validation while waiting for the library lock.
    with patch.object(b,'rules_changed',side_effect=[False,True]):
        job=post('apply',id=job['id'],ids=[aid])
        assert job['status']=='review' and job['phase']=='simulate' and m.digest(opus)==old
    job=post('apply',id=job['id'],ids=[aid])
    moved=m.LIBRARY/'Exemple/Old'/opus.name
    assert job['status']=='done' and moved.exists() and not opus.exists(),job
    assert m.digest(moved)!=old
    post('apply',409,id=job['id'],ids=[aid])
    assert status()['restorableIds']==[aid]
    with patch.dict(b.audio.tags.policy,{'genre':'changed'}):
        job=post('restore',id=job['id'],ids=[aid])
    assert status()['restorableIds']==[]
    assert job['entries'][0]['status']=='restored' and m.digest(opus)==old and not moved.exists(),job
    assert [c.args[1] for c in notify.call_args_list]==['Deleted','Created']*2
    print('Moteurs intégrés · audio, déplacement, restauration et notifications OK')
