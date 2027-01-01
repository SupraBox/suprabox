"""Private rotation through HTTP, worker and account isolation without live services."""
from pathlib import Path
from unittest.mock import patch
import tempfile
import json
import time
import session_fixture
import server
import playlist_dynamic as d
import personal_access
import playlist_ui as ui
import playlist_profiles
import listen_history
import library_ui

client=server.app.test_client()
actor=personal_access.INITIAL
auth=('admin','test')
def post(path,**data):
    return client.post('/api/playlists/'+path,auth=auth,headers={'X-SupraBox':server.token},json=data)
def index():
    return client.get('/api/playlists',auth=auth).json
def action(rev,op,expected=200,**body):
    response=post('dynamic',draftId=key,revision=rev,action=op,**body)
    assert response.status_code==expected,(response.status_code,response.data)
def ids():
    return [t['fileId'] for t in index()['drafts'][0]['tracks']]
tracks=[dict(fileId=k,artist=k,title=k,energy=60,playable=True,recordingId=k,
             durationMs=180000,familyApproved=True,traits=set()) for k in 'abcdefghi']
with tempfile.TemporaryDirectory() as tmp, patch.object(ui.pipeline,'STATE',Path(tmp)), \
        patch.object(playlist_profiles,'inventory',return_value=tracks), \
        patch.object(library_ui,'data',{'files':{k:dict(stamp=[1]) for k in 'abcdefghi'}}):
    draft=post('preview',name='Route en famille',profileIds=['local'],count=3,pinned=['b']).json
    key,rev=draft['draftId'],draft['revision']
    assert post('save',draftId=key,revision=rev).status_code==200
    before=ids()
    cfg=dict(days=1,rate=100,count=3,recent=7)
    action(rev,'configure',400,**cfg)
    with listen_history.database() as db:
        db.execute("INSERT INTO consent VALUES (?,'history','local')",(actor,))
        db.execute("INSERT INTO listens VALUES (?,'ev','d','[1]',120000,180000,'ended',1,?)",(actor,int(time.time())))
    action(rev,'configure',409,remote=True,confirm=True,**cfg)
    action(rev,'configure',**cfg)
    assert index()['dynamic'][key]['days']==1
    assert post('weekly',draftId=key,revision=rev,enabled=True,weekday=4,discovery=40).status_code==400
    d.tick(server.app)
    assert ids()==before
    with patch.object(d,'time') as clock:
        clock.time.return_value=time.time()+86500
        with patch.object(d,'enabled',return_value=False):
            d.tick(server.app)
            assert ids()==before
        d.tick(server.app)
        assert ids()!=before and 'b' in ids() and 'd' not in ids()
        assert len(index()['dynamic'][key]['history'])==1
        d.tick(server.app)
        assert len(index()['dynamic'][key]['history'])==1
    new=index()['drafts'][0]['revision']
    action(rev,'now',409)
    action(new,'restore',400,restore=rev)
    action(new,'restore',restore=rev,confirm=True)
    assert ids()==before
    saved=index()['drafts'][0]['revision']
    action(saved,'configure',days=7,count=4,recent=0,rate=30)
    action(saved,'now')
    assert len(ids())==4
    action(index()['drafts'][0]['revision'],'disable')
    assert 'days' not in index()['dynamic'][key]
    with patch.object(personal_access,'account',return_value='another-account'):
        assert index()['dynamic']=={}
        action(rev,'now',409)
# The worker refreshes the Jellyfin profile without a browser or stored discovery snapshot.
with patch('jelly_config.connection',return_value=dict(url='https://fake.invalid',key='management',users={'u':'X'})), \
        patch('personal.fetch_for_owner',return_value=[('Audio',dict(Id='i',Path='/data/music/a',UserData={'PlayCount':8}))]) as fetch, \
        patch.object(d,'enabled',return_value=True), patch.object(d.playlist_session,'still_active',return_value=True):
    signals=d.rotation_signals(actor,'u',{'actor':'u'})
    scope=dict(profileIds=['u'],accountKey=actor,rotationSignals={'u':signals})
    snapshot=playlist_profiles.snapshots(['u'],scope)['u']
    assert next(iter(snapshot['files'].values()))['plays']==8
    assert fetch.call_args.kwargs['audio_only']
print('Rotation privée, planification, écoutes récentes, consentement, historique et restauration OK')
