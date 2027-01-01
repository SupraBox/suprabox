"""Private temporary mounts and Flask session doubles, no network."""
from pathlib import Path
import tempfile
import time
from unittest.mock import patch
from flask import Flask
import access_policy
import library_beta as beta

app=Flask(__name__)
app.testing=True
app.before_request(access_policy.guard)
app.register_blueprint(beta.bp)
client=app.test_client()
url='/admin/library-migrations'
role=dict(id='fixture',username='fixture',provider='local',role='user')


def poll():
    deadline=time.monotonic()+10
    while time.monotonic()<deadline:
        state=client.get(url).json
        if not state['job']['running']:
            assert not state['job']['error'],state
            return state
        time.sleep(.015)
    raise AssertionError('Worker timeout')


with tempfile.TemporaryDirectory() as tmp, patch.object(access_policy.accounts,'current_user',return_value=None) as current, \
     patch.object(access_policy.accounts,'check_csrf',return_value=True) as csrf:
    for root in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        path=Path(tmp)/root
        path.mkdir()
        setattr(beta.m,root,path)
    beta.m.TARGET='direct'
    assert client.get(url).status_code==client.get('/collection/variants').status_code==401
    current.return_value=role
    beta.lib.albums={'a':dict(id='a',artist='Artist',album='Demo',editionInfo={'variants':[]},files=[dict(root='archive',codec='FLAC',rel='private')])}
    assert b'private' not in client.get('/collection/variants').data
    assert client.get('/collection/variants').json['albums'][0]['id']=='a'
    assert client.get(url).status_code==client.post(url,json={'action':'simulate'}).status_code==403
    role['role']='admin'
    csrf.return_value=False
    assert client.post(url,json={'action':'simulate'}).status_code==403
    csrf.return_value=True
    with patch.object(beta.storage,'measure',return_value=(0,dict(readonly=True,writable=True),{})):
        assert not client.get(url).json['writable']
        for action in ('simulate','apply','resume','restore'):
            assert client.post(url,json=dict(action=action,confirm=True)).status_code==403
    assert not list(beta.m.STATE.iterdir())
    assert client.post(url,json={'action':'apply','token':'fake'}).status_code==400
    assert client.post(url,json={'action':'restore','token':'fake','confirm':True}).status_code==409
    assert client.post(url,json={'action':'simulate','ids':[]}).status_code==400
    beta.lib.data=dict(time=1,partial=False)
    assert client.post(url,json={'action':'simulate'}).status_code==202
    state=poll()
    assert state['detail']['blocked'][0]['label']=='Artist · Demo' and state['detail']['errors']
    token=state['selected']['token']
    assert state['selected']['phase']=='review'
    assert client.get(url+'?batch=missing').status_code==404
    assert client.post(url,json=dict(action='resume',token=token,confirm=True)).status_code==409
    assert client.post(url,json=dict(action='apply',token=token,confirm=True)).status_code==409
    print('Rôles, CSRF, droits de montage, worker, historique et refus de lot bloqué OK')
    # Drive a valid saved simulation through the asynchronous API. Media I/O
    # and crash recovery are exercised separately in test_library_migration.py.
    import threading
    engine=beta.engine
    folder=engine._folder('b'*32)
    folder.mkdir()
    engine._save(folder/'plan.json',dict(profile=state['profile'],volumes=[],errors=[],
        blocked=[],unchanged=[],backupBytes=20,plans=[dict(label='Demo',estimatedBytes=10,rows=[{}])]))
    digest=beta.m.digest(folder/'plan.json')
    token=folder.name+'.'+digest

    def phase(value,n):
        engine._save(folder/'state.json',dict(phase=value,done=n,total=1,indexed=n,digest=digest))

    phase('review',0)
    started=threading.Event()
    def apply(t,stop):
        assert token==t
        phase('applying',0)
        started.set()
        until=time.monotonic()+5
        while not stop():
            assert time.monotonic()<until
            time.sleep(.01)
    def send(action):
        return client.post(url,json=dict(action=action,token=token,confirm=True)).status_code
    with patch.object(engine,'apply',apply),patch.object(engine,'resume',lambda t,stop:phase('applied',1)), \
         patch.object(engine,'restore',lambda t,stop:phase('restored',1)):
        assert send('apply')==202 and started.wait(3)
        assert send('apply')==409
        assert client.post(url,json=dict(action='pause',batch='wrong')).status_code==409
        assert client.post(url,json=dict(action='pause',batch=folder.name)).status_code==202
        assert poll()['selected']['phase']=='applying'
        assert send('resume')==202 and poll()['selected']['restorable']
        assert send('restore')==202 and poll()['selected']['phase']=='restored'
        assert send('apply')==409
    print('Confirmation, exclusion mutuelle, suspension, reprise et restauration API OK')
