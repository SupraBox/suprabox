"""Offline Authelia fixture. Real OAuth client, PKCE, JWK and ID token validation."""
import base64
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from contextlib import nullcontext
import unittest
from unittest.mock import patch, Mock
from urllib.parse import parse_qs, unquote_plus, urlsplit

from flask import Flask
from joserfc import jwt
from joserfc.jwk import RSAKey
import requests

import oidc_auth as oidc

ISSUER = 'https://auth.example.test'
SITE = 'https://music.example.test'
CLIENT = 'supra'
SECRET = 'fake-client-value'
CONFIG = dict(issuer=ISSUER,clientId=CLIENT,clientSecret=SECRET,redirectUri=SITE+oidc.CALLBACK,
              enabled=True,allowedGroup='listeners',adminGroup='managers',autoCreate=True,syncRoles=True)


class Provider:
    def __init__(self):
        self.key = RSAKey.generate_key(2048,parameters={'kid':'test'})
        self.signer = self.key
        self.discovery = dict(issuer=ISSUER,authorization_endpoint=ISSUER+'/authorize',
                              token_endpoint=ISSUER+'/token',jwks_uri=ISSUER+'/keys',
                              userinfo_endpoint=ISSUER+'/userinfo',response_types_supported=['code'],
                              code_challenge_methods_supported=['S256'],
                              token_endpoint_auth_methods_supported=['client_secret_basic'],
                              id_token_signing_alg_values_supported=['RS256'])
        self.profile = dict(sub='subject-1',preferred_username='Alex',groups=['listeners'])
        self.overrides = {}
        self.calls = []
        self.redirect = False

    def send(self,req,**kwargs):
        self.calls.append(req.url)
        assert not kwargs['allow_redirects'] and kwargs['verify'] and kwargs['timeout']
        assert req.url.startswith(ISSUER+'/')
        response = requests.Response()
        response.status_code = 200
        response._content_consumed = True
        if req.url==ISSUER+'/.well-known/openid-configuration':
            result = self.discovery
        elif req.url==ISSUER+'/keys':
            result = dict(keys=[self.key.as_dict(private=False)])
        elif req.url==ISSUER+'/token':
            assert req.method=='POST'
            scheme, encoded = req.headers['Authorization'].split()
            assert scheme == 'Basic'
            credentials = base64.b64decode(encoded, validate=True).decode().split(':', 1)
            assert list(map(unquote_plus, credentials)) == [CLIENT, SECRET]
            args = parse_qs(req.body)
            assert args['code']==['grant'] and args['redirect_uri']==[CONFIG['redirectUri']]
            assert args['grant_type']==['authorization_code']
            digest = hashlib.sha256(args['code_verifier'][0].encode()).digest()
            assert self.query['code_challenge']==[base64.urlsafe_b64encode(digest).decode().rstrip('=')]
            now = int(time.time())
            claims = dict(iss=ISSUER,sub='subject-1',aud=CLIENT,nonce=self.query['nonce'][0],
                          iat=now,exp=now+120)
            claims.update(self.overrides)
            signed = jwt.encode(dict(alg='RS256',kid='test'),claims,self.signer)
            result = dict(access_token='access-value',token_type='Bearer',id_token=signed)
        elif req.url==ISSUER+'/userinfo':
            assert req.headers['Authorization']=='Bearer access-value'
            result = self.profile
        else:
            raise AssertionError(req.url)
        if self.redirect:
            response.status_code = 302
            response.headers['Location']='https://outside.example.test/'
        response._content = json.dumps(result).encode()
        response.headers['Content-Type']='application/json'
        return response


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.provider = Provider()
        self.accounts = SimpleNamespace(Conflict=ValueError,oidc_change=lambda **kw:nullcontext(),current_user=Mock(return_value={'role':'admin'}),
                                        check_csrf=Mock(return_value=True),login_oidc=Mock(return_value={'id':'opaque'}))
        for change in (patch.dict(sys.modules,accounts=self.accounts,pipeline=SimpleNamespace(STATE=self.root)),
                       patch.object(requests.Session,'send',side_effect=self.provider.send)):
            change.start()
            self.addCleanup(change.stop)
        oidc.pending.clear()
        self.app = Flask(__name__)
        self.app.register_blueprint(oidc.bp)
        self.client = self.app.test_client()

    def post(self,action,**kw):
        r = self.client.post('/admin/oidc',base_url=SITE,json=dict(action=action,**kw))
        self.assertNotIn(SECRET,r.get_data(as_text=True))
        return r

    def configure(self):
        r = self.post('save',**CONFIG)
        self.assertEqual(r.status_code,200,r.data)
        self.assertTrue(r.json['secretConfigured'] and oidc.enabled())

    def start(self,page='/'):
        r = self.client.get('/auth/oidc/start',base_url=SITE,query_string={'next':page})
        self.assertEqual(r.status_code,302)
        self.assertTrue(r.location.startswith(ISSUER+'/authorize?'))
        self.provider.query = params = parse_qs(urlsplit(r.location).query)
        self.assertEqual(params['response_type'],['code'])
        self.assertEqual(params['code_challenge_method'],['S256'])
        self.assertEqual(params['redirect_uri'],[SITE+oidc.CALLBACK])
        self.assertNotIn('code_verifier',params)
        self.assertNotIn(SECRET,r.location)
        for flag in ['Secure','HttpOnly','SameSite=Lax','Path=/']:
            self.assertIn(flag,r.headers['Set-Cookie'])
        return params['state'][0]

    def callback(self,state,client=None,**extra):
        r = (client or self.client).get(oidc.CALLBACK,base_url=SITE,
            query_string=dict(state=state,code='grant',**extra))
        self.assertEqual(r.status_code,303)
        return r.location

    def test_module_requires_admin_csrf_https_and_valid_provider(self):
        def toggle(value,site=SITE):
            with self.app.test_request_context('/centre',method='POST',base_url=site):
                return oidc.set_module_enabled(value)
        with self.assertRaises(ValueError):
            toggle(True)
        self.configure()
        self.assertIs(toggle(False),False)
        disabled=oidc.read()
        self.assertEqual(disabled,dict(CONFIG,enabled=False))
        for value in (1, 'true', None):
            with self.assertRaises(ValueError):
                toggle(value)
        for site in ('http://music.example.test','https://other.example.test'):
            with self.assertRaises(ValueError):
                toggle(True,site)
        self.accounts.check_csrf.return_value=False
        with self.assertRaises(ValueError):
            toggle(True)
        self.accounts.check_csrf.return_value=True
        self.accounts.current_user.return_value={'role':'user'}
        with self.assertRaises(ValueError):
            toggle(True)
        self.accounts.current_user.return_value={'role':'admin'}
        self.provider.redirect=True
        with self.assertRaises(ValueError):
            toggle(True)
        self.assertEqual(oidc.read(),disabled)
        self.provider.redirect=False
        self.assertIs(toggle(True),True)
        self.assertEqual(oidc.read(),CONFIG)
        self.assertNotIn(SECRET,oidc.path().read_text())

    def test_digest_refused(self):
        for action in ('test','save'):
            result = self.post(action, **dict(CONFIG,clientSecret='$pbkdf2-sha512$fake'))
            self.assertEqual(result.status_code,400)
            self.assertIn('Random Password',result.json['error'])
            self.assertNotIn(b'fake',result.data)
        self.assertFalse(self.provider.calls)

    def test_setup(self):
        self.assertFalse(oidc.enabled())
        self.assertEqual(self.client.get('/auth/oidc/start',base_url=SITE).location,'/login?error=oidc')
        self.assertFalse(self.provider.calls)
        self.assertEqual(self.post('test',**CONFIG).status_code,200)
        self.assertFalse(oidc.enabled())
        self.configure()
        self.assertEqual(oidc.path().stat().st_mode & 0o777,0o600)
        self.assertEqual(self.post('save',clientSecret='').status_code,200)
        self.assertEqual(self.post('save',issuer='https://other.example.test').status_code,400)
        self.assertEqual(self.post('save',redirectUri='http://music.example.test/auth/oidc/callback').status_code,400)
        self.assertNotIn(SECRET,self.client.get('/admin/oidc',base_url=SITE).get_data(as_text=True))
        self.accounts.check_csrf.return_value=False
        self.assertEqual(self.post('disable').status_code,403)
        self.accounts.current_user.return_value={'role':'user'}
        self.assertEqual(self.client.get('/admin/oidc',base_url=SITE).status_code,403)
        self.assertTrue(oidc.enabled())

    def test_return_page(self):
        self.configure()
        for target in ('/library','/performance','//other.example','/auth/logout','/library?x=1'):
            expected = target if target in ('/library','/performance') else '/'
            self.assertEqual(self.callback(self.start(target),next='/users'),expected)

    def test_login(self):
        self.configure()
        state = self.start()
        self.assertEqual(self.callback(state,groups='managers',role='admin'),'/')
        self.accounts.login_oidc.assert_called_once_with(ISSUER,'subject-1','Alex',['listeners'],
                                                        {k:CONFIG[k] for k in oidc.POLICY})
        self.assertNotEqual(self.callback(state),'/')
        self.assertEqual(self.provider.calls.count(ISSUER+'/token'),1)
        self.provider.profile['groups']=[]
        self.accounts.login_oidc.side_effect=PermissionError
        self.assertNotEqual(self.callback(self.start()),'/')
        self.assertEqual(self.accounts.login_oidc.call_args.args[3],[])

    def test_basic_reserved_characters(self):
        with patch.dict(globals(), SECRET='fake+test%21:/= &'):
            self.assertEqual(self.post('save', **dict(CONFIG, clientSecret=SECRET)).status_code, 200)
            self.assertEqual(self.callback(self.start()), '/')

    def test_diagnostic(self):
        self.configure()
        state = self.start()
        response = requests.Response()
        response.status_code = 401
        response._content = b'{"error":"invalid_client","error_description":"private-detail"}'
        with patch.object(requests.Session, 'send', return_value=response):
            self.assertEqual(self.callback(state), '/login?error=oidc')
        r = self.client.get('/admin/oidc',base_url=SITE)
        self.assertIn('Client refusé',r.json['lastAttempt']['message'])
        self.assertNotIn(b'private-detail', r.data)
        self.accounts.current_user.return_value={'role':'user'}
        self.assertEqual(self.client.get('/admin/oidc',base_url=SITE).status_code,403)

    def test_binding(self):
        self.configure()
        self.assertNotEqual(self.callback(self.start(),self.app.test_client()),'/')
        self.assertNotEqual(self.callback('unknown'),'/')
        state = self.start()
        oidc.pending[state]['expires']=0
        self.assertNotEqual(self.callback(state),'/')
        self.assertNotEqual(self.callback(self.start(),iss='wrong'),'/')
        self.assertNotEqual(self.callback(self.start(),error='denied'),'/')
        state = self.start()
        self.post('disable')
        self.assertNotEqual(self.callback(state),'/')
        self.assertNotIn(ISSUER+'/token',self.provider.calls)

    def test_transport(self):
        for url in ['http://music.example.test','https://other.example.test']:
            if url.startswith('http:'):
                r = self.client.post('/admin/oidc',base_url=url,json=dict(action='save',**CONFIG))
                self.assertEqual(r.status_code,400)
            self.configure()
            self.assertEqual(self.client.get('/auth/oidc/start',base_url=url).location,'/login?error=oidc')
        state = self.start()
        self.provider.redirect = True
        self.assertNotEqual(self.callback(state),'/')
        self.assertEqual(self.provider.calls[-1],ISSUER+'/token')
        self.accounts.login_oidc.assert_not_called()
        self.assertEqual(self.post('disable').status_code,200)
        self.assertFalse(oidc.enabled())

    def test_claims(self):
        self.configure()
        now = int(time.time())
        for data in [dict(iss='wrong'),dict(aud='wrong'),dict(aud=[CLIENT,'other']),
                     dict(azp='other'),dict(nonce='other'),dict(sub='wrong'),
                     dict(exp=now-20),dict(nbf=now+120),dict(iat=now+600),
                     dict(at_hash='wrong')]:
            with self.subTest(data=data):
                self.provider.overrides=data
                self.assertNotEqual(self.callback(self.start()),'/')
        self.provider.overrides={}
        self.provider.profile['groups']='listeners'
        self.assertNotEqual(self.callback(self.start()),'/')
        self.provider.profile['groups']=['listeners']
        self.provider.signer=RSAKey.generate_key(2048)
        self.assertNotEqual(self.callback(self.start()),'/')
        self.accounts.login_oidc.assert_not_called()

    def test_discovery(self):
        for changes in [dict(issuer='wrong'),dict(code_challenge_methods_supported=['plain']),
                        dict(jwks_uri='http://auth.example.test/jwks'),
                        dict(token_endpoint='https://other.example.test/token'),
                        dict(userinfo_endpoint=ISSUER+'@other.example.test/info')]:
            with patch.dict(self.provider.discovery,changes):
                self.assertEqual(self.post('save',**CONFIG).status_code,502)
        self.provider.redirect=True
        self.assertEqual(self.post('test',**CONFIG).status_code,502)
        self.assertFalse(oidc.enabled())
        self.assertEqual(set(self.provider.calls),{ISSUER+'/.well-known/openid-configuration'})


@unittest.skipUnless(importlib.util.find_spec('accounts') and importlib.util.find_spec('auth_ui'),
                     'Modules du fil Administration requis')
class Sessions(unittest.TestCase):
    @patch.dict('os.environ',SUPRABOX_PASSWORD='fiction-only-local-test')
    def test_group_revocation_and_local_access(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(sys.modules,pipeline=SimpleNamespace(STATE=Path(tmp))):
            import accounts
            import auth_ui
            provider = Provider()
            app = Flask(__name__)
            app.register_blueprint(auth_ui.bp)
            app.register_blueprint(oidc.bp)
            @app.post('/centre/<int:flag>')
            def change_module(flag):
                try:
                    return {'enabled':oidc.set_module_enabled(bool(flag))}
                except ValueError:
                    return '',409

            admin = app.test_client()
            listener = app.test_client()
            with patch.object(accounts.m,'STATE',Path(tmp)), patch.object(requests.Session,'send',side_effect=provider.send):
                accounts.init('fiction-only-local-test')
                def session(client):
                    return client.get('/auth/session',base_url=SITE).json
                def login(client):
                    flow = client.get('/auth/oidc/start',base_url=SITE)
                    provider.query = parse_qs(urlsplit(flow.location).query)
                    return client.get(oidc.CALLBACK,base_url=SITE,query_string=dict(
                        code='grant',state=provider.query['state'][0])).location

                def local():
                    return admin.post('/auth/login',base_url=SITE,
                        headers={'X-SupraBox':session(admin)['csrf']},
                        json=dict(username='admin',password='fiction-only-local-test'))
                self.assertEqual(local().status_code,200)
                resp = admin.post('/admin/oidc',base_url=SITE,json=dict(action='save',**CONFIG),
                                  headers={'X-SupraBox':session(admin)['csrf']})
                self.assertEqual(resp.status_code,200)
                self.assertTrue(session(listener)['oidcEnabled'])
                self.assertEqual(session(admin)['user']['provider'],'local')
                self.assertEqual(local().status_code,200)
                provider.profile['groups']=['listeners','managers']
                self.assertEqual(login(listener),'/')
                initial = session(listener)['user']
                self.assertEqual(initial['role'],'admin')
                second = app.test_client()
                provider.profile['groups']=['listeners']
                self.assertEqual(login(second),'/')
                self.assertIsNone(session(listener)['user'])
                current = session(second)['user']
                self.assertEqual(current['id'],initial['id'])
                self.assertEqual(current['role'],'user')
                provider.profile['groups']=[]
                self.assertNotEqual(login(listener),'/')
                self.assertIsNone(session(second)['user'])
                provider.redirect = True
                self.assertEqual(listener.get('/auth/oidc/start',base_url=SITE).location,'/login?error=oidc')
                self.assertEqual(local().status_code,200)
                with patch.dict('os.environ',SUPRABOX_PASSWORD=''):
                    self.assertIsNone(session(admin)['user'])
                    self.assertEqual(local().status_code,403)
                # A deployment that changes the local login gate clears prior sessions.
                accounts.init()
                provider.redirect = False
                provider.profile['groups']=['listeners','managers']
                self.assertEqual(login(listener),'/')
                def toggle(client, flag):
                    return client.post('/centre/'+str(flag),base_url=SITE,
                                       headers={'X-SupraBox':session(client)['csrf']})
                self.assertEqual(toggle(listener,0).status_code,409)
                self.assertEqual(listener.post('/admin/users',base_url=SITE,
                    headers={'X-SupraBox':session(listener)['csrf']},
                    json=dict(action='disable',id=initial['id'])).status_code,409)
                def disable(action='disable'):
                    return listener.post('/admin/oidc',base_url=SITE,json=dict(action=action,enabled=False),
                                         headers={'X-SupraBox':session(listener)['csrf']})
                with patch.dict('os.environ',SUPRABOX_PASSWORD=''):
                    self.assertEqual(disable().status_code,409)
                    self.assertEqual(disable('save').status_code,409)
                self.assertEqual(disable().status_code,409)
                self.assertEqual(local().status_code,200)
                logout=admin.post('/auth/logout',base_url=SITE,headers={'X-SupraBox':session(admin)['csrf']})
                self.assertEqual(logout.status_code,200)
                self.assertEqual(disable().status_code,409)
                self.assertEqual(oidc.read(),CONFIG)
                self.assertEqual(local().status_code,200)
                resp=disable()
                self.assertEqual(resp.status_code,200)
                self.assertEqual(oidc.read(),dict(CONFIG,enabled=False))
                self.assertIsNone(session(listener)['user'])
                self.assertEqual(local().status_code,200)
                self.assertEqual(session(admin)['user']['id'],'local-admin')
                self.assertEqual(toggle(admin,1).json,{'enabled':True})
                self.assertEqual(oidc.read(),CONFIG)
                self.assertEqual(toggle(admin,0).json,{'enabled':False})
                self.assertEqual(oidc.read(),dict(CONFIG,enabled=False))


if __name__=='__main__':
    unittest.main()
