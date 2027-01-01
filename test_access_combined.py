"""Flask integration using real role checks, isolated state and no external services."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import server

def post(c,path,**body):
    token=c.get('/auth/session').json['csrf']
    return c.post(path,json=body,headers={'X-SupraBox':token})

with TemporaryDirectory() as tmp, patch.object(server.m,'STATE',Path(tmp)), patch.dict('os.environ',SUPRABOX_PASSWORD='temporary-local-test-only'):
    server.app.testing=True
    password='temporary-local-test-only'
    server.accounts.init(password)
    a,u=server.app.test_client(),server.app.test_client()
    assert a.get('/admin/users').status_code==401
    assert a.get('/auth/session').json['oidcEnabled'] is False
    assert post(a,'/auth/login',username='admin',password=password).json['user']['role']=='admin'
    assert a.get('/admin/oidc').status_code==200
    assert post(a,'/admin/users',action='create',username='member',role='user',password=password).status_code==200
    assert post(u,'/auth/login',username='member',password=password).json['user']['role']=='user'
    assert u.get('/api').json['jobs']==[]
    for route in ['/admin/users','/admin/oidc','/users','/preferences','/maintenance']:
        assert u.get(route).status_code==403,route
    assert u.post('/auth/logout').status_code==403
    with patch('playlist_session.disconnect_current',side_effect=OSError()) as close:
        assert post(u,'/auth/logout').status_code in (200,204)
        close.assert_called_once()
    assert u.get('/api').status_code==401
    assert a.get('/admin/users').status_code==200
    print('Deux sessions, autorisations, CSRF, SSO facultatif et déconnexion OK')

# Verify all UI dependencies against the actual role policy, without an external server.
import re
with TemporaryDirectory() as tmp, patch.object(server.m,'STATE',Path(tmp)), patch.dict('os.environ',SUPRABOX_PASSWORD='temporary-local-test-only'):
    server.accounts.init(password)
    a,u=server.app.test_client(),server.app.test_client()
    post(a,'/auth/login',username='admin',password=password)
    post(a,'/admin/users',action='create',username='member',role='user',password=password)
    post(u,'/auth/login',username='member',password=password)
    for client,pages in [(a,server.access_policy.PAGES),(u,['/account','/dashboard','/library','/playlists','/discovery','/'])]:
        for url in pages:
            html=client.get(url+'?embedded=1')
            assert html.status_code==200,url
            if url in ('/','/dashboard','/account'):
                assert ('id="playedRail"' in html.text)==(url!='/account'),url
                assert ('id="listenTabs"' in html.text)==(url=='/account'),url
            for src in re.findall(r'(?:href|src|data-supra)="(/static/[^"]+)"',html.text):
                assert client.get(src).status_code==200,(url,src)
    for route in ['/admin/library-migrations','/admin/recovery','/admin/schedule']:
        assert u.get(route).status_code==403,route
    for route in ['/api/listens','/api/playlists/shared','/collection/variants']:
        assert u.get(route).status_code==200,route
    assert post(u,'/api/listens/consent',service='history',enabled=True).status_code==204
    assert not a.get('/api/listens').json['enabled']['history']
    assert u.get('/api/listens').json['enabled']['history']
    print('Bêta · pages, ressources par rôle, historique privé OK')

# SSO-only entry, explicit logout and a broken configuration must never enable passwords.
with TemporaryDirectory() as tmp, patch.object(server.m,'STATE',Path(tmp)), patch.dict('os.environ',SUPRABOX_PASSWORD='temporary-local-test-only'):
    server.accounts.init(password)
    client=server.app.test_client()
    assert post(client,'/auth/login',username='admin',password=password).status_code==200
    server.oidc_auth.write(dict(server.oidc_auth.DEFAULTS,enabled=True))
    assert client.get('/login?local=1').status_code==200
    assert client.get('/auth/session').json['localEnabled']
    assert client.get('/admin/users').status_code==200
    client=server.app.test_client()
    assert client.get('/login').location=='/auth/oidc/start'
    assert client.get('/login?next=/library').location=='/auth/oidc/start?next=/library'
    assert client.get('/login?next=//other.example').location=='/auth/oidc/start'
    assert post(client,'/auth/login',username='admin',password=password).status_code==200
    import os
    os.environ.pop('SUPRABOX_PASSWORD')
    assert client.get('/api').status_code==401
    assert client.get('/auth/session').json['user'] is None
    assert post(client,'/auth/login',username='admin',password=password).status_code==403
    for url in ('/login','/login?expired=1','/login?local=1'):
        assert client.get(url).location=='/auth/oidc/start'
    # HTTP / bad provider configuration terminates at the retry page.
    result=client.get('/library',headers={'Accept':'text/html'},follow_redirects=True)
    assert result.status_code==200 and result.request.query_string==b'error=oidc'
    assert client.get('/login?logout=1').status_code==200
    assert client.get('/login',headers={'Sec-Fetch-Dest':'iframe'}).status_code==200
    assert client.get('/auth/session').json['oidcEnabled']
    (Path(tmp)/'oidc.json').write_text('{}')
    assert client.get('/auth/session').json['oidcEnabled']
    assert post(client,'/auth/login',username='admin',password=password).status_code==403
    print('SSO exclusif, API, échec sans boucle et refus du repli local OK')

with TemporaryDirectory() as tmp, patch.object(server.m,'STATE',Path(tmp)), patch.dict('os.environ'):
    server.accounts.init(password)
    client=server.app.test_client()
    os.environ.pop('SUPRABOX_PASSWORD',None)
    for value in (None,'','   '):
        if value is not None:
            os.environ['SUPRABOX_PASSWORD']=value
        assert not client.get('/auth/session').json['localEnabled']
        assert post(client,'/auth/login',username='admin',password=password).status_code==403
    os.environ['SUPRABOX_PASSWORD']='different-configuration'
    server.accounts.init()
    assert post(client,'/auth/login',username='admin',password='different-configuration').status_code==401
    assert post(client,'/auth/login',username='admin',password=password).status_code==200
    print('Accès local indépendant du SSO, sans remplacement du mot de passe OK')
