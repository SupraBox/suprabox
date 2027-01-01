"""Offline regression for independent providers and reversible switches."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from flask import Flask
import requests
import community as c
import discovery as d
import module_policy as policy
import pipeline
import weekly_charts as charts

app = Flask(__name__)
app.register_blueprint(d.bp)
app.testing = True
client = app.test_client()
gid = '00000000-0000-4000-8000-000000000001'
album = dict(artist='Artist', album='Album', files=[dict(release='rel', groupId=gid, recording='rec')])
chart = dict(id='fr', provider='Test', country='FR', week='2024-W01',
             albums=[dict(rank=1, title='Album', artist='Artist', musicbrainzId=gid)])

with tempfile.TemporaryDirectory() as tmp, patch('personal_access.account',return_value='acct'), \
        patch.dict('sys.modules',extensions=SimpleNamespace(charts=lambda:[chart])), \
        patch.object(c.session,'request',side_effect=AssertionError('Network forbidden')):
    pipeline.STATE = Path(tmp)
    c.init()
    charts.save(dict(chart,provider='ListenBrainz'),internal=True)
    c.store('rating:'+gid,dict(votes=20,rating=4))
    c.store('group:'+gid,dict(plays=32))
    for module in ('musicbrainz','listenbrainz','jellyfin'):
        policy.set_enabled(module,False)
    with patch.object(charts,'listenbrainz') as lb, patch.object(d,'discography') as mb:
        d.worker('chart',None)
        d.update_artist('aid',True)
        lb.assert_not_called()
        mb.assert_not_called()
    assert not d.state['errors'] and not d.start('artists')
    assert not c.start([album])
    for key in ['mb','lb']:
        try:
            c.remote(key,'https://fixture.invalid')
            raise AssertionError('Expected disabled provider')
        except requests.RequestException:
            pass
    assert not c.details(album)['lb'] and not c.details(album)['rating']
    assert [s['id'] for s in charts.sources()] == ['plugin.fr']
    assert client.get('/discover/list?source=listenbrainz&week=2024-01').json == []
    assert client.get('/discover/list?source=plugin.fr&week=2024-01').json[0]['cover'] is None
    with patch.object(d.ps,'profiles',side_effect=AssertionError), patch.object(d.ps,'sync',side_effect=AssertionError):
        assert client.get('/discover/home').json['profiles']=={'local':'Bibliothèque'}
        assert client.get('/discover/home?profile=other').status_code==404
        assert client.post('/discover/sync',json={}).status_code==404
        assert client.post('/discover',json={'action':'artists'}).status_code==404
    for provider in ['listenbrainz','musicbrainz']:
        policy.set_enabled(provider,True)
        with patch.object(c,'remote',side_effect=requests.Timeout) as remote:
            c.update(album,True,{})
            assert remote.called and {call.args[0] for call in remote.call_args_list}=={provider[0]+'b'}
        policy.set_enabled(provider,False)
    for module in ('musicbrainz','listenbrainz'):
        policy.set_enabled(module,True)
    assert c.details(album)['lb']['plays']==32 and c.details(album)['rating']==4
    assert len(charts.sources())==2
print('Discovery switches and third-party charts OK')
