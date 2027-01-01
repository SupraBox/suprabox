"""Offline HTTP contract. Run alone with python -m unittest test_integration_access."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import extensions
import community
import module_policy
import server


CENTER = '/admin/integrations'
EXTENSIONS = '/admin/extensions'
PASSWORD = 'local-test-password-only'
TOKEN = 'bearer-canary-4302'
GITHUB = 'github-canary-8701'
ORIGIN = 'http://fixture-charts:8080'
MANIFEST = extensions.manifest(dict(api=1, id='fixturecharts', name='Fixture Charts', version='1', capabilities=['charts']))
CHART = dict(id='weekly', provider='Fixture', country='FR', week='2026-W51',
             albums=[dict(rank=1, artist='Private chart canary', title='Example')])
INSTALL = dict(action='install', url=ORIGIN, token=TOKEN, manifest=MANIFEST)


class IntegrationAccess(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)

        def start(ctx):
            obj = ctx.start()
            self.addCleanup(ctx.stop)
            return obj

        self.root = Path(tmp.name)
        start(patch.object(extensions.m, 'STATE', self.root))
        start(patch.dict(os.environ, SUPRABOX_PLUGIN_ORIGINS=ORIGIN, SUPRABOX_KEY_FILE='',
                         SUPRABOX_SANDBOX='0', SUPRABOX_PASSWORD=PASSWORD))
        self.probe = start(patch.object(extensions, '_probe', return_value=(MANIFEST, CHART)))
        self.managed = start(patch.object(extensions, '_managed_token', return_value=TOKEN))
        self.fetch = start(patch.object(extensions, '_fetch', side_effect=AssertionError('Network')))
        start(patch.dict(community.cache,clear=True))
        community.init()
        server.accounts.init(PASSWORD)
        self.admin, self.csrf = self.login('admin')

    def login(self, name):
        client = server.app.test_client()
        token = client.get('/auth/session').get_json()['csrf']
        response = client.post('/auth/login', headers={'X-SupraBox': token},
                               json=dict(username=name, password=PASSWORD))
        self.assertEqual(response.status_code, 200)
        return client, client.get('/auth/session').get_json()['csrf']

    def check_public(self, response):
        self.assertTrue(response.cache_control.no_store)
        output = response.get_data(as_text=True) + str(response.headers)
        for secret in (TOKEN, GITHUB, PASSWORD, self.csrf, str(self.root), 'Private chart canary'):
            self.assertNotIn(secret, output)
        if response.is_json:
            self.assertNotRegex(output, r'(?i)"(?:token|githubToken|password|credential|secret|authorization)"\s*:')

    def send(self, body):
        response = self.admin.post(EXTENSIONS, json=body, headers={'X-SupraBox': self.csrf})
        self.check_public(response)
        return response

    def success(self, **body):
        response = self.send(body)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def acknowledged(self, **body):
        # Use the same valid payload for denial and success. A malformed body
        # must not accidentally prove that the acknowledgement gate works.
        before = extensions._load()
        for extra in ({}, {'thirdPartyAcknowledged': False}, {'thirdPartyAcknowledged': 1},
                      {'thirdPartyAcknowledged': 'true'}, {'thirdPartyAcknowledged': None}):
            with self.subTest(action=body['action'], extra=extra):
                self.probe.reset_mock()
                self.managed.reset_mock()
                with patch.object(extensions, '_save') as save, patch.object(extensions, '_notify') as notify:
                    response = self.send({**body, **extra})
                    self.assertIn(response.status_code, (400, 403))
                    save.assert_not_called()
                    notify.assert_not_called()
                    self.probe.assert_not_called()
                    self.managed.assert_not_called()
                self.assertEqual(extensions._load(), before)
        return self.success(**body, thirdPartyAcknowledged=True)

    def test_roles_and_csrf(self):
        response = self.admin.post('/admin/users', headers={'X-SupraBox': self.csrf},
                                   json=dict(action='create', username='member', password=PASSWORD))
        self.assertIn(response.status_code, (200, 201))
        member, other = self.login('member')
        anonymous = server.app.test_client()
        payload = dict(INSTALL, thirdPartyAcknowledged=True)
        for client, token, expected in ((anonymous, self.csrf, 401), (member, other, 403)):
            for path in (EXTENSIONS, CENTER, '/admin/operating-profile'):
                with self.subTest(path=path, expected=expected):
                    response = client.get(path)
                    self.assertEqual(response.status_code, expected)
                    self.check_public(response)
            self.assertEqual(client.post(CENTER+'/toggle',headers={'X-SupraBox':token},
                json=dict(id='jellyfin',enabled=False,confirmed=True)).status_code,expected)
            response = client.post(EXTENSIONS, json=payload, headers={'X-SupraBox': token})
            self.assertEqual(response.status_code, expected)
            self.check_public(response)
        for headers in ({}, {'X-SupraBox': 'wrong'}, {'X-SupraBox': other}):
            response = self.admin.post(EXTENSIONS, json=payload, headers=headers)
            self.assertEqual(response.status_code, 403)
            self.check_public(response)
        self.probe.assert_not_called()
        self.assertEqual(extensions._load(), {})
        self.assertEqual(self.admin.post(CENTER, json={}, headers={'X-SupraBox': self.csrf}).status_code, 405)

    def test_operating_profiles(self):
        path='/admin/operating-profile'
        headers={'X-SupraBox':self.csrf}
        def post(data):
            return self.admin.post(path,headers=headers,json={'modules':data})
        community.store(module_policy.STORE,dict(dlna=False))
        r=self.admin.get(path).json
        self.assertEqual(r['profile'],'full')
        prefs=r['presets']
        self.assertEqual(self.admin.post(path,json={'modules':prefs['listening']}).status_code,403)
        for bad in (None,{},dict(r['modules'],health=0),dict(r['modules'],oidc=True)):
            self.assertEqual(post(bad).status_code,400)
        self.assertEqual(post(prefs['listening']).json['profile'],'listening')
        community.cache.clear()
        community.init()
        self.assertEqual(self.admin.get(path).json['profile'],'listening')
        self.assertFalse(module_policy.enabled('dlna'))
        for url in ('/traitement','/maintenance'):
            self.assertEqual(self.admin.get(url).location,'/library')
        for url in ('/collection/retag/id','/collection/opus/id','/import/zip','/maintenance/health','/batch/simulate','/organize/simulate'):
            self.assertEqual(self.admin.post(url,headers=headers,json={}).status_code,403,url)
        flags=dict(prefs['listening'],metadata=True,discovery=False)
        self.assertEqual(post(flags).json['profile'],'custom')
        self.assertEqual(self.admin.get('/traitement').location,'/maintenance')
        self.assertEqual(self.admin.get('/discovery').location,'/library')
        self.assertTrue(module_policy.batch_allowed(dict(ops=['clean'])))
        self.assertFalse(module_policy.batch_allowed(dict(ops=['clean','encode'])))
        self.assertFalse(module_policy.batch_allowed(dict(ops=[],organize={})))
        self.assertEqual(post(prefs['management']).json['profile'],'management')
        self.assertEqual(post(prefs['full']).json['profile'],'full')
        self.assertFalse(module_policy.enabled('dlna'))

    def test_eq_existing_settings(self):
        community.store(module_policy.STORE,dict(dlna=False))
        self.assertTrue(module_policy.enabled('equalizer'))
        self.assertFalse(module_policy.enabled('dlna'))
        module_policy.set_enabled('equalizer',False)
        community.init()
        self.assertFalse(module_policy.enabled('equalizer'))
        self.assertEqual(self.admin.get('/api/player/eq-profiles').status_code,404)

    def test_eq_profiles(self):
        path='/api/player/eq-profiles'
        self.assertEqual(self.admin.get(path).status_code,200)
        hdr={'X-SupraBox':self.csrf}
        self.admin.post('/admin/users',headers=hdr,json=dict(action='create',username='listener',password=PASSWORD))
        listener,csrf=self.login('listener')
        for asset in ('equalizer.js','eq-audio.js','eq-ui.js','eq-ui.css'):
            with listener.get('/static/'+asset) as response:
                self.assertEqual(response.status_code,200)
            self.assertEqual(server.app.test_client().get('/static/'+asset).status_code,401)
        add=dict(action='save',name='Café',bands=[1.5]*10,intensity=25)
        self.assertEqual(listener.post(path,json=add).status_code,403)
        self.assertEqual(self.admin.post(path,headers=hdr,json=add).status_code,200)
        self.assertEqual(self.admin.post(path,headers=hdr,json=add).status_code,409)
        other,_=self.login('admin')
        self.assertEqual(other.get(path).json['profiles'][0]['bands'],add['bands'])
        self.assertEqual(listener.get(path).json['profiles'],[])
        self.assertEqual(listener.post(path,headers={'X-SupraBox':csrf},json=add).status_code,200)
        for kw in [dict(bands=[6.1]*10),dict(intensity=-1),dict(name=''),dict(uid='other'),dict(bands=[True]*10)]:
            self.assertEqual(self.admin.post(path,headers=hdr,json={**add,**kw}).status_code,400)
        self.assertEqual(self.admin.post(path,headers=hdr,json={'action':'remove','name':'Café'}).json['profiles'],[])
        self.assertEqual(listener.get(path).json['profiles'][0]['intensity'],25)

    def test_switches(self):
        def toggle(key,value,confirm=True):
            return self.admin.post(CENTER+'/toggle',json=dict(id=key,enabled=value,confirmed=confirm),
                                   headers={'X-SupraBox':self.csrf})
        self.assertEqual(self.admin.post(CENTER+'/toggle',json={}).status_code,403)
        for key in ('storage','external:jellyfin','unknown',[],None):
            self.assertEqual(toggle(key,False).status_code,400)
        for invalid in (1,0,'true',None):
            self.assertEqual(toggle('jellyfin',invalid).status_code,400)
            self.assertEqual(toggle('jellyfin',False,invalid).status_code,400)
        self.assertEqual(toggle('oidc',True).status_code,409)
        self.assertTrue(module_policy.enabled('equalizer'))
        self.assertEqual(toggle('equalizer',True).status_code,409)
        for key in module_policy.KEYS:
            if key=='oidc':
                continue
            self.assertEqual(toggle(key,False).status_code,200,key)
            self.assertEqual(toggle(key,False).status_code,409)
        community.init()
        snapshot=self.admin.get(CENTER).json
        self.assertFalse(any(snapshot['switches'].values()))
        self.assertNotIn('storage',snapshot['switches'])
        self.assertTrue(all(m['status']=='disabled' for m in snapshot['modules'] if m['id']!='storage'))
        page=self.admin.get('/library?embedded=1').get_data(as_text=True)
        self.assertIn('data-modules-off="jellyfin musicbrainz',page)
        for key in module_policy.KEYS:
            if key!='oidc':
                self.assertEqual(toggle(key,True).status_code,200,key)
        self.assertIn('data-modules-off=""',self.admin.get('/library?embedded=1').get_data(as_text=True))

    def test_admin_assets(self):
        for suffix in ('css', 'js'):
            response = self.admin.get('/static/integrations.'+suffix)
            self.assertEqual(response.status_code, 200)
            response.close()

    def test_admin_inventory(self):
        self.success(**INSTALL, thirdPartyAcknowledged=True)
        items = extensions._load()
        items[MANIFEST['id']]['githubToken'] = GITHUB
        extensions._save(items)
        self.probe.reset_mock()
        response = self.admin.get(EXTENSIONS)
        self.assertEqual(response.status_code, 200)
        self.check_public(response)
        response = self.admin.get(CENTER)
        self.assertEqual(response.status_code, 200)
        self.check_public(response)
        self.assertNotIn(ORIGIN, response.get_data(as_text=True))
        self.probe.assert_not_called()
        self.fetch.assert_not_called()
        data = response.get_json()
        self.assertIsInstance(data['modules'], list)
        ids = set()
        for module in data['modules']:
            self.assertEqual(set(module), {'id', 'name', 'origin', 'status', 'capabilities', 'description', 'href'})
            self.assertNotIn(module['id'], ids)
            ids.add(module['id'])
            self.assertIn(module['origin'], ('builtin', 'third-party'))
            self.assertIn(module['status'], ('active', 'disabled', 'available', 'error'))
            self.assertIsInstance(module['capabilities'], list)
            self.assertEqual(set(module['description']), {'fr', 'en'})
            for value in (module['id'], module['name'], *module['capabilities'], *module['description'].values()):
                self.assertIsInstance(value, str)
                self.assertTrue(value.strip())
            href = module['href']
            self.assertIsInstance(href, str)
            self.assertFalse(urlsplit(href).scheme or urlsplit(href).netloc)
            self.assertNotIn('\\', href)
        self.assertTrue(any(m['origin'] == 'builtin' for m in data['modules']))
        self.assertTrue(any(m['origin'] == 'third-party' and m['status'] == 'disabled'
                            for m in data['modules']))

    def test_install_enable_accept_disable(self):
        key = MANIFEST['id']
        self.acknowledged(**INSTALL)
        self.assertFalse(extensions._load()[key]['enabled'])
        self.acknowledged(action='configure', id=key, enabled=True, hours=24)
        self.assertTrue(extensions._load()[key]['enabled'])
        self.probe.return_value = (dict(MANIFEST, version='2'), CHART)
        self.success(action='refresh', id=key)
        self.assertEqual(extensions._load()[key]['pending'], '2')
        self.acknowledged(action='accept', id=key, version='2')
        self.assertEqual(extensions._load()[key]['version'], '2')
        self.success(action='configure', id=key, enabled=False, hours=24)
        self.assertFalse(extensions._load()[key]['enabled'])

    def test_provider_error_is_redacted(self):
        self.probe.side_effect = ValueError(f'{ORIGIN} {TOKEN} {GITHUB} {self.root}')
        response = self.send(dict(INSTALL, thirdPartyAcknowledged=True))
        self.probe.assert_called_once()
        self.assertIn(response.status_code, (400, 502))
        self.assertEqual(extensions._load(), {})

    def test_managed_add(self):
        self.acknowledged(action='add', url=ORIGIN, manifest=MANIFEST)
        self.assertFalse(extensions._load()[MANIFEST['id']]['enabled'])

    def test_package_and_rollback(self):
        for version in ('1', '2'):
            doc = dict(api=1, id='fixturelink', name='Example', type='search-link',
                       url='https://example.org/search?q={q}', version=version)
            document = json.dumps(doc)
            preview = self.success(action='preview', document=document)
            self.acknowledged(action='package', document=document, before=preview['before'],
                              digest=preview['package']['digest'])
        item = extensions._load()['fixturelink']
        self.assertEqual(item['version'], '2')
        self.acknowledged(action='rollback', id='fixturelink', digest=item['history'][0]['digest'])
        self.assertEqual(extensions._load()['fixturelink']['version'], '1')

    def test_inventory_is_local_and_never_grants_builtin_rights(self):
        impostor = dict(id='jellyfin', name='Jellyfin', origin='builtin', enabled=True,
                        href='/users', capabilities=['login','reencode'], kind='search-link',
                        token=TOKEN, githubToken=GITHUB, url=ORIGIN)
        with patch.object(extensions,'_load',return_value={'jellyfin':impostor}), \
             patch('socket.getaddrinfo',side_effect=AssertionError('DNS')), \
             patch('jelly_config.configured',side_effect=ValueError(TOKEN)):
            response=self.admin.get(CENTER)
        self.check_public(response)
        modules={m['id']:m for m in response.json['modules']}
        self.assertEqual(modules['jellyfin']['origin'],'builtin')
        self.assertEqual(modules['jellyfin']['status'],'error')
        other=modules['external:jellyfin']
        self.assertEqual(other['origin'],'third-party')
        self.assertEqual(other['capabilities'],['search-link'])
        self.assertEqual(other['href'],'/settings?section=extensions')
        self.assertNotIn(ORIGIN, response.get_data(as_text=True))

    def test_unavailable_extension_store(self):
        with patch.object(extensions,'_load',side_effect=RuntimeError(TOKEN)):
            response=self.admin.get(CENTER)
        self.check_public(response)
        self.assertTrue(any(m['status']=='error' and m['origin']=='third-party'
                            for m in response.json['modules']))


if __name__ == '__main__':
    unittest.main()
