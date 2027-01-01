"""Offline chart contract, profile isolation, migration and failure recovery."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
from flask import Flask
import community as c
import discovery
import pipeline
import preferences
import weekly_charts as charts

app = Flask(__name__)
app.register_blueprint(discovery.bp)
app.testing = True
client = app.test_client()
gid = '00000000-0000-4000-8000-000000000001'
row = dict(artist='Test', title='Album', rank=7, musicbrainzId=gid)
fr = dict(id='fr', provider='Local', country='FR', week='2024-W01', albums=[row])
lb = dict(payload=dict(from_ts=1704067200, release_groups=[
    dict(artist_name='Test', release_group_name='Album', release_group_mbid=gid)]))


def fetch(source, week='2024-02'):
    response = client.get('/discover/list', query_string=dict(source=source, week=week))
    assert response.status_code == 200
    return response.json


with tempfile.TemporaryDirectory() as tmp, patch('personal_access.account', return_value='alpha') as account, \
        patch('personal.profiles', return_value={}), patch.object(c, 'remote', return_value=lb) as remote, \
        patch.dict('sys.modules', extensions=SimpleNamespace(charts=lambda: [fr])):
    pipeline.STATE = Path(tmp)
    c.init()
    c.store('settings-v1', {'SNEP_ENABLED':False})
    with patch.object(preferences, 'apply'):
        preferences.init()
    assert c.get('settings-v1') == {'CHARTS_ENABLED':False}
    with patch.object(discovery, 'start') as start:
        discovery.scheduled_check()
        start.assert_not_called()
    c.store('chart:2023-52', [dict(artist='Test', title='Ancien', rank=3, cover='https://invalid')])
    old = fetch('archive', '2023-52')[0]
    assert not old['cover']
    c.store('account:alpha:mark:'+old['mark'], 'favorite')
    warnings = []
    charts.refresh(warnings.append)
    assert not warnings and remote.call_args.kwargs['params']['range'] == 'week'
    assert fetch('listenbrainz', '2024-01')[0]['gid'] == gid
    fr.update(week='2024-W02', albums=[dict(row,rank=2),dict(artist='B',title='Entrée',rank=3)])
    remote.side_effect = TimeoutError()
    charts.refresh(warnings.append)
    assert warnings == ['ListenBrainz']
    c.init()
    a,b = fetch('plugin.fr')
    assert a['previous'] == 7 and a['best'] == 2 and b['new']
    assert 'Local nº 2' in a['why'] and fetch('plugin.fr','2024-01')[0]['best'] == 7
    assert fetch('listenbrainz','2024-01')[0]['mark'] == a['mark']
    assert not fetch('other') and not fetch('listenbrainz')
    assert client.get('/discover/home').json['shelves']['saved'][0]['title'] == 'Ancien'
    account.return_value = 'beta'
    assert not client.get('/discover/home').json['shelves']['saved']
    for invalid in [dict(fr,week='2024-W54'),dict(fr,id='bad:key'),dict(fr,albums=[]),
                    dict(fr,albums=[dict(row,rank=True)]),dict(fr,albums=[row,row]),
                    dict(fr,albums=[dict(row,musicbrainzId='wrong')])]:
        try:
            charts.save(invalid)
            raise AssertionError('Accepted malformed chart')
        except ValueError:
            pass
    assert fetch('plugin.fr')[0]['rank'] == 2
    charts.save(dict(fr,week='2024-W04',albums=[row]))
    gap = fetch('plugin.fr','2024-04')[0]
    assert not gap['new'] and gap['previous'] is None and gap['best'] == 2
    remote.side_effect = None
    fr.update(albums=[])
    discovery.worker('chart', None)
    assert discovery.state['errors'] == ['Classement externe invalide']
    assert c.get('weekly-attempt') and not c.get('weekly-run')
    assert fetch('plugin.fr')[0]['rank'] == 2
    fr.update(albums=[row],week='2024-W04')
    discovery.state['errors'] = []
    discovery.worker('chart', None)
    assert c.get('weekly-run')
    assert charts.sources()[1]['weeks'] == ['2024-04','2024-02','2024-01']
print('Weekly charts OK')
