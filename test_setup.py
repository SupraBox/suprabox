"""Clean start, upgrade and setup controls with isolated application state."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import accounts, server, community, pipeline, preferences

with TemporaryDirectory() as tmp, patch.dict('os.environ',SUPRABOX_PASSWORD='demo-password-local-tests'):
    root=Path(tmp)
    pipeline.STATE=root
    for name in ('accounts.sqlite3','catalog.json','queue.sqlite','community.sqlite','worker.lock'):
        path=root/name
        path.touch()
        assert not server.new_install()
        path.unlink()
    assert server.new_install()
    with patch.dict('os.environ',SUPRABOX_INITIAL_PROFILE='invalid'):
        try:
            server.init_configuration()
        except ValueError as exc:
            assert 'SUPRABOX_INITIAL_PROFILE' in str(exc)
        else:
            raise AssertionError('Profil inconnu accepté')
    assert server.new_install()
    server.init_configuration()
    assert server.module_policy.profile()['profile']=='listening'
    assert community.get('setup-pending-v1') is True
    assert not server.new_install()

    def login():
        client=server.app.test_client()
        csrf=client.get('/auth/session').json['csrf']
        response=client.post('/auth/login',headers={'X-SupraBox':csrf},
                             json=dict(username='admin',password='demo-password-local-tests'))
        assert response.status_code==200
        return client,response.json
    url='/settings?section=setup'
    anon=server.app.test_client()
    assert anon.get(url).status_code==401
    assert anon.get('/static/setup.js').status_code==401
    cli,session=login()
    assert session['setupPending']
    assert b'id="guide"' in cli.get(url).data
    assert b'id="openSetup"' in cli.get('/settings').data
    assert cli.get('/static/setup.js').status_code==200
    assert cli.get('/static/setup.css').status_code==200
    assert cli.post('/preferences',json=dict(changes={},finishSetup=True)).status_code==403
    with patch.object(accounts,'current_user',return_value=dict(id='u',role='user',username='u',provider='local')):
        assert cli.get(url).status_code==403
        assert cli.get('/static/setup.js').status_code==403
        assert cli.post('/preferences',json=dict(changes={},finishSetup=True)).status_code==403
    def finish(changes,previous):
        return cli.post('/preferences',json=dict(changes=changes,previous=previous,finishSetup=True),
                        headers={'X-SupraBox':session['csrf']})
    assert finish({'CLEAN_INPUT':True},{'CLEAN_INPUT':False}).status_code==400
    assert finish({'STABILITY':-5},{'STABILITY':180}).status_code==400
    assert finish({'STABILITY':25},{'STABILITY':42}).status_code==400
    assert community.get('setup-pending-v1') is True
    preferences.save(dict(changes={'ACCENT':'red','OPUS_KBPS':192}))
    assert finish({'DELIVERY_FORMAT':'mp3','MP3_KBPS':256},{'DELIVERY_FORMAT':'opus','MP3_KBPS':320}).status_code==200
    community.init()
    preferences.init()
    assert not login()[1].get('setupPending')
    assert preferences.values()['OPUS_KBPS']==192 and preferences.values()['MP3_KBPS']==256
    assert preferences.values()['ACCENT']=='red'
    assert finish({},{}).status_code==200
    server.db.close()
    server.guard_file.close()
print('Assistant, accès, reprise, conservation des préférences et mise à jour OK')
