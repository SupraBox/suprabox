"""Offline Flask dispatch tests. Auth doubles only exist in this test process."""
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from flask import Blueprint, request


user = dict(id='test-1', username='Demo', role='user', provider='oidc')
admin = dict(id='test-2', username='Demo', role='admin', provider='local')
sessions = {'alice':user, 'bob':admin}


def current():
    return sessions.get(request.cookies.get('fixture'))


def csrf():
    return 'token-' + current()['id']


accounts = SimpleNamespace(current_user=current, csrf_token=csrf,
                           check_csrf=lambda: request.headers.get('X-SupraBox') == csrf())
auth = Blueprint('test_auth', __name__)
oidc = Blueprint('test_oidc', __name__)


@auth.post('/auth/login')
def login():
    return '', 204 if request.headers.get('X-SupraBox')=='anonymous' else 403


@auth.route('/api/language', methods=['GET','POST'])
@auth.post('/api/player/fade')
@auth.get('/auth/session')
@auth.post('/auth/logout')
@auth.route('/admin/users', methods=['GET','POST'])
@oidc.get('/auth/oidc/start')
@oidc.get('/auth/oidc/callback')
@oidc.route('/admin/oidc', methods=['GET','POST'])
def accepted():
    return '',204


with patch.dict(sys.modules, accounts=accounts, auth_ui=SimpleNamespace(bp=auth),
                oidc_auth=SimpleNamespace(bp=oidc,enabled=lambda:False)):
    import server
    import access_policy as policy

app = server.app
app.testing = True
inventory = list(app.url_map.iter_rules())


@app.route('/unclassified', methods=['GET','POST','PUT','PATCH','DELETE'])
def unclassified():
    raise AssertionError('Unknown view executed')


def client(session=None):
    c = app.test_client()
    if session:
        c.set_cookie('fixture',session)
    return c


def headers(actor=user):
    return {'X-SupraBox':'token-'+actor['id']}


class Access(unittest.TestCase):
    def setUp(self):
        # Playback and personal data resolve the account module at request time.
        provider = patch.dict(sys.modules, accounts=accounts)
        provider.start()
        self.addCleanup(provider.stop)
        self.anonymous = client()
        self.user = client('alice')
        self.admin = client('bob')

    def test_inventory(self):
        routes = {(verb,rule.rule) for rule in inventory for verb in rule.methods-{'HEAD','OPTIONS'}}
        self.assertEqual(routes,set(policy.ROUTES))
        print(len(inventory),'règles Flask,',len(routes),'couples méthode et route')

    def test_all_fixed_permissions(self):
        # Exercise Flask dispatch without performing any action in a real view.
        views = {r.endpoint:(lambda **kw: ('',204)) for r in inventory}
        with patch.dict(app.view_functions,views):
            for rule in inventory:
                path = rule.build({k:1 if k=='index' else 'sample' for k in rule.arguments})[1]
                for verb in rule.methods-{'OPTIONS','HEAD'}:
                    level = policy.ROUTES[verb,rule.rule]
                    if level in ('service','relay','agent'):
                        self.assertEqual(self.anonymous.open(path,method=verb).status_code,403)
                        continue
                    if level=='mixed' or level=='public':
                        continue
                    with self.subTest(path=path,method=verb):
                        self.assertEqual(self.anonymous.open(path,method=verb).status_code,401)
                        expected = 204 if level=='user' else 403
                        self.assertEqual(self.user.open(path,method=verb,headers=headers()).status_code,expected)
                        self.assertEqual(self.admin.open(path,method=verb,headers=headers(admin)).status_code,204)
                        if verb=='POST':
                            self.assertEqual(self.admin.post(path).status_code,403)
                            self.assertEqual(self.user.post(path,headers=headers(admin)).status_code,403)

    def test_login_and_direct_pages(self):
        self.assertEqual(self.anonymous.get('/health').data,b'ok')
        for path in ('/auth/session','/auth/oidc/start','/auth/oidc/callback'):
            self.assertEqual(self.anonymous.get(path).status_code,204)
        self.assertEqual(self.anonymous.post('/auth/login').status_code,403)
        self.assertEqual(self.anonymous.post('/auth/login',headers={'X-SupraBox':'anonymous'}).status_code,204)
        self.assertEqual(self.anonymous.get('/api',auth=('admin','fake')).status_code,401)
        html = {'Accept':'text/html'}
        self.assertEqual(self.anonymous.get('/library',headers=html).location,'/login?next=/library')
        with patch.object(app,'send_static_file',side_effect=lambda name:name):
            self.assertEqual(self.anonymous.get('/login').data,b'login.html')
            self.assertEqual(self.admin.get('/users').data,b'users.html')
        for url in ('/users','/settings','/maintenance','/storage','/traitement'):
            self.assertEqual(self.user.get(url+'?embedded=1',headers=html).status_code,403)
            self.assertEqual(self.user.get(url,headers=html).status_code,403)
        for url in ('/static/users.html','/static/index.html','/static/settings.js','/static/integrations.js','/static/integrations.css','/static/../server.py'):
            self.assertEqual(self.user.get(url).status_code,403)
        for asset in ('app.webmanifest','icon-192.png','icon-512.png','icon-180.png'):
            with self.anonymous.get('/static/'+asset) as response:
                self.assertEqual(response.status_code,200)
                if asset.endswith('.webmanifest'):
                    self.assertIn(response.mimetype,('application/manifest+json','application/json'))
        self.assertEqual(self.anonymous.get('/static/install.js').status_code,401)
        self.assertEqual(self.anonymous.get('/static/library.js').status_code,401)
        self.assertEqual(self.anonymous.get('/static/audio-engine.js').status_code,401)
        for c,url in ((self.anonymous,'/static/style.css'),(self.user,'/static/player.js'),
                      (self.user,'/static/audio-engine.js')):
            with c.get(url) as r:
                self.assertEqual(r.status_code,200)

    def test_default_and_role_change(self):
        for verb in ('GET','HEAD','POST','PUT','PATCH','DELETE','OPTIONS'):
            self.assertEqual(self.admin.open('/unclassified',method=verb,headers=headers(admin)).status_code,403)
        self.assertEqual(self.admin.head('/preferences').status_code,405)
        self.assertEqual(self.user.head('/api/backups').status_code,405)
        self.assertEqual(self.user.head('/api/activity').status_code,403)
        self.assertEqual(self.admin.get('/admin/users').status_code,204)
        with patch.dict(admin,role='user'):
            self.assertEqual(self.admin.get('/admin/users').status_code,403)
        with patch.dict(admin,role='unknown'):
            self.assertEqual(self.admin.get('/api').status_code,403)
        with patch.dict(sessions,bob=None):
            self.assertEqual(self.admin.get('/api').status_code,401)

    def test_mixed(self):
        with patch.dict(app.view_functions,{'discovery.action':accepted,
                        'playlist_sync.endpoint':lambda action:('',204),
                        'collection.file':lambda kind,id:('',204)}):
            for action in ('level','ignore','mark','auto','stop','chart','artists','other',[]):
                body = dict(action=action)
                expected = 204 if action in ('level','ignore','mark') else 403
                self.assertEqual(self.user.post('/discover',headers=headers(),json=body).status_code,expected)
                self.assertEqual(self.user.post('/discover',json=body).status_code,403)
            self.assertEqual(self.admin.post('/discover',headers=headers(admin),json={'action':'auto'}).status_code,204)
            for action in ('preview','apply','consent','schedule','restore','recover','unknown'):
                url = '/api/playlists/jellyfin/'+action
                self.assertEqual(self.user.post(url,headers=headers()).status_code,403 if action=='unknown' else 204)
                self.assertEqual(self.user.post(url).status_code,403)
            self.assertEqual(self.user.get('/collection/cover/x').status_code,204)
            self.assertEqual(self.user.get('/collection/tags/x').status_code,403)
            self.assertEqual(self.admin.get('/collection/unknown/x').status_code,403)

    def test_private_resources(self):
        for url in ('/collection/trash','/collection/preview','/collection/output/id/1',
                    '/cover/id','/repair/options','/batch/history','/api/activity',
                    '/api/storage','/admin/users','/admin/oidc','/api/playlists/audio',
                    '/corrections/history/id','/organize/progress/ticket','/simulation/progress'):
            with self.subTest(url=url):
                self.assertEqual(self.user.get(url).status_code,403)
        for url in ('/collection/scan/all','/collection/remove/id','/collection/recover/id',
                    '/import/zip','/action/publish/id','/collection/community','/batch/apply',
                    '/api/backups','/organize/restore','/admin/users','/admin/oidc',
                    '/api/playlists/audio','/preferences','/repair/apply'):
            with self.subTest(url=url):
                self.assertEqual(self.user.post(url,headers=headers(),json={'role':'admin'}).status_code,403)

    def test_api_and_filtered_data(self):
        with patch.object(server,'jobs',return_value=[dict(id='private',status='done')]) as jobs:
            result = self.user.get('/api').json
            jobs.assert_not_called()
            self.assertEqual(result['user'],user)
            self.assertEqual(result['token'],headers()['X-SupraBox'])
            self.assertFalse(result['writable'] or result['jobs'])
            self.assertIn(b'private',self.admin.get('/api').data)
        with patch.dict(server.lib.state,message='private',error='private'), \
             patch.dict(server.lib.data,errors=['private']), \
             patch.object(server.lib,'albums',{}):
            for path in ('/collection/state','/collection'):
                self.assertNotIn(b'private',self.user.get(path).data)
                self.assertIn(b'private',self.admin.get(path).data)
        detail = dict(id='a',files=[dict(id='f',stamp=['private'],rel='private',fp='private')])
        with patch.dict(app.view_functions,{'collection.album':lambda id:detail}):
            self.assertEqual(self.user.get('/collection/album/a').json['files'],[dict(id='f')])
            self.assertIn(b'private',self.admin.get('/collection/album/a').data)

    def test_streams(self):
        import catalog
        key = 'a'*32
        for op in ('stream','gain','waveform','signal','lyrics'):
            url = '/listen/'+op+'/'+key
            self.assertEqual(self.anonymous.get(url).status_code,401)
            with patch.dict(app.view_functions, audio=lambda **kw: ('',204)):
                self.assertEqual(self.user.get(url).status_code,204)
                self.assertEqual(self.admin.get(url+'-1').status_code,204)
            self.assertEqual(self.user.get(url+'-1').status_code,403)
            self.assertEqual(self.user.head(url+'-1').status_code,403)
        self.assertEqual(self.user.get('/listen/preview/'+key).status_code,403)
        self.assertEqual(self.user.post('/listen/dlna',headers=headers()).status_code,403)
        self.assertEqual(self.anonymous.get('/listen/cast/expired').status_code,404)
        self.assertEqual(self.user.get('/listen/unknown/'+key).status_code,403)
        with tempfile.TemporaryDirectory() as tmp, patch.object(server.m,'LIBRARY',Path(tmp).resolve()):
            p = server.m.LIBRARY/'sample.opus'
            p.write_bytes(b'fake')
            f = dict(id=key,root='library',rel=p.name,stamp=catalog.stamp(p))
            with patch.dict(server.lib.data,files={key:f}):
                url = '/listen/stream/'+key
                with self.user.get(url,headers={'Range':'bytes=1-2'}) as r:
                    self.assertEqual((r.status_code,r.data),(206,b'ak'))
                p.write_bytes(b'changed')
                self.assertEqual(self.user.get(url).status_code,409)


if __name__=='__main__':
    unittest.main()
