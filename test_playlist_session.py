"""Quick Connect contract exercised through Flask and fake HTTP connections only."""
import json
import os
import re
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from flask import Flask
import playlist_session as ps


USER = 'a'*32
SECOND = 'b'*32
BASE = '/api/playlists/session'


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.cfg = dict(url='http://internal.invalid',key='management-key',
                        users={USER:'Alice',SECOND:'Bob'})
        self.calls = []
        self.ready = False
        self.enabled = True
        self.server = 'server-one'
        self.actor = USER
        self.me = None
        self.fail = ''
        self.device = None
        for change in (patch('personal_access.account',return_value='account-a'),
                       patch.dict(os.environ,JELLYFIN_PLAYLIST_URL='https://tls.invalid/jelly',
                                  JELLYFIN_PLAYLIST_PRIVATE_VERIFIED=''),
                       patch.object(ps.jelly_config,'connection',return_value=self.cfg),
                       patch.object(ps.http.client,'HTTPSConnection',side_effect=self.fake),
                       patch.object(ps.http.client,'HTTPConnection',side_effect=self.fake)):
            change.start()
            self.addCleanup(change.stop)
        self.app = Flask(__name__)
        self.app.register_blueprint(ps.bp)
        self.client = self.app.test_client()
        self.addCleanup(self.clear)

    def clear(self):
        for key in list(ps._sessions):
            ps._drop(key)

    def fake(self, host, port, timeout):
        conn = SimpleNamespace(close=lambda:None)
        def request(method,path,headers,body):
            self.assertNotIn(self.cfg['key'],str((headers,body,path)))
            if host=='internal.invalid':
                self.assertEqual((method,path,body),('GET','/System/Info/Public',None))
                self.assertNotIn('Authorization',headers)
            elif host!='jellyfin':
                self.assertEqual(host,'tls.invalid')
                self.assertTrue(path.startswith('/jelly/'))
                path = path[6:]
            self.calls.append((method,path))
            if self.fail and path.startswith(self.fail):
                raise OSError('quick-secret access-token management-key')
            auth = headers.get('Authorization','')
            device = re.search(r'DeviceId="([^"]+)"',auth)
            if path=='/System/Info/Public':
                result = dict(Id=self.server if host=='tls.invalid' else 'server-one',Version='12.4.0')
            elif path=='/QuickConnect/Enabled':
                result = self.enabled
            elif path=='/QuickConnect/Initiate':
                self.assertEqual(method,'POST')
                self.device = device[1]
                result = dict(Secret='quick-secret',Code='123456',DeviceId=self.device)
            elif path=='/QuickConnect/Connect?secret=quick-secret':
                self.assertEqual(method,'GET')
                result = dict(Authenticated=self.ready,DeviceId=device[1])
            elif path=='/Users/AuthenticateWithQuickConnect':
                self.assertEqual(method,'POST')
                self.assertEqual(json.loads(body),{'Secret':'quick-secret'})
                result = dict(User=dict(Id=str(UUID(self.actor))),AccessToken='access-token-'+self.actor,
                              ServerId=self.server,SessionInfo=dict(DeviceId=device[1]))
            elif path=='/Users/Me':
                self.assertIn('Token="access-token-',auth)
                result = dict(Id=self.me or auth.split('access-token-')[1][:32],ServerId=self.server)
            else:
                self.assertEqual((method,path),('POST','/Sessions/Logout'))
                self.assertIn('Token="access-token-',auth)
                result = {}
            conn.getresponse = lambda:SimpleNamespace(status=200,read=lambda n:json.dumps(result).encode())
        conn.request = request
        return conn

    def call(self, suffix='', client=None, status=200):
        c = client or self.client
        response = c.open(BASE+suffix,method='POST' if suffix else 'GET',json={} if suffix else None,
                          base_url='https://localhost')
        self.assertEqual(response.status_code,status)
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        for secret in ('quick-secret','access-token','management-key','tls.invalid'):
            self.assertNotIn(secret,str(response.headers)+response.get_data(as_text=True))
        return response.json

    def login(self, client=None):
        self.call('/start',client)
        self.ready = True
        return self.call('/check',client)

    def test_flow(self):
        self.assertTrue(self.call()['available'])
        start = self.call('/start')
        self.assertEqual(set(start),{'code','expiresAt'})
        self.assertEqual(start['code'],'123456')
        cookie = self.client.get_cookie(ps.COOKIE)
        self.assertTrue(cookie.secure and cookie.http_only and cookie.same_site=='Strict')
        self.assertTrue(self.call('/check')['pending'])
        self.ready = True
        state = self.call('/check')
        self.assertTrue(state['connected'])
        self.assertFalse(state['pending'] or state['canPublish'])
        self.assertEqual((state['actor'],state['name']),(USER,'Alice'))
        self.assertNotIn(cookie.value,ps._sessions)
        self.assertNotEqual(self.client.get_cookie(ps.COOKIE).value,cookie.value)
        with self.client:
            self.call()
            session = ps.owner_session()
            self.assertEqual(set(session),{'deviceId','actor','serverId','url','token','version','privateVerified'})
            self.assertEqual(session['url'],ps.connection()['url'])
            self.assertEqual(session['deviceId'],self.device)
            self.assertFalse(session['privateVerified'])
        os.environ['JELLYFIN_PLAYLIST_PRIVATE_VERIFIED']='server-one@12.4.0'
        self.assertTrue(self.call()['canPublish'])
        for approval,allowed in [('',False),('other@12.4.0',False),('server-one@12.3.0',False),('server-one@12.4.0',True)]:
            self.cfg['privateServer']=approval
            self.assertEqual(self.call()['canPublish'],allowed)
        self.assertFalse(self.call('/logout')['connected'])
        self.assertIn(('POST','/Sessions/Logout'),self.calls)
        self.assertIsNone(self.client.get_cookie(ps.COOKIE))

    def test_private_network(self):
        base='http://192.168.10.8:8787'
        self.cfg['url']='http://jellyfin:8096'
        with patch.dict(os.environ,JELLYFIN_PLAYLIST_URL='',SUPRABOX_PLAYLIST_ORIGIN=''):
            self.assertEqual(self.client.post(BASE+'/start',base_url=base).status_code,409)
            os.environ['SUPRABOX_PLAYLIST_ORIGIN']=base
            self.assertEqual(self.client.post(BASE+'/start',base_url='http://192.168.10.9:8787').status_code,409)
            result=self.client.post(BASE+'/start',base_url=base)
            self.assertEqual(result.status_code,200)
            self.assertIn('Path=/api/playlists',result.headers['Set-Cookie'])
            self.assertTrue(any('Path=/api/listens' in cookie and 'HttpOnly' in cookie
                                for cookie in result.headers.getlist('Set-Cookie')))
            self.assertIn('HttpOnly',result.headers['Set-Cookie'])
            self.assertNotIn('Secure',result.headers['Set-Cookie'])
            state=self.client.get(BASE,base_url=base).json
            self.assertTrue(state['pending'] and state['lan'])
            self.assertEqual(state['code'],result.json['code'])
            self.assertFalse(self.app.test_client().get(BASE,base_url=base).json['pending'])
            self.ready=True
            linked=self.client.post(BASE+'/check',base_url=base).json
            self.assertTrue(linked['connected'])
            self.assertNotIn('code',linked)
            self.client.post(BASE+'/logout',base_url=base)
            self.assertFalse(ps._sessions)

    def test_shared_local_address(self):
        base='http://192.168.10.8:8787'
        with patch.dict(os.environ,DLNA_BASE_URL=base,SUPRABOX_PLAYLIST_ORIGIN=''):
            self.assertEqual(self.client.post(BASE+'/start',base_url=base).status_code,409)
            with patch.dict(ps.preferences.overrides,QUICK_CONNECT_LAN=True):
                self.assertEqual(self.client.post(BASE+'/start',base_url=base).status_code,200)
                self.assertTrue(self.client.get(BASE,base_url=base).json['pending'])
                self.assertEqual(self.client.post(BASE+'/start',base_url=base[:-1]+'8').status_code,409)
            self.assertFalse(self.client.get(BASE,base_url=base).json['available'])

    def test_isolation(self):
        other = self.app.test_client()
        self.login()
        first = self.device
        self.assertFalse(self.call('',other)['connected'])
        self.actor = SECOND
        self.login(other)
        self.assertNotEqual(first,self.device)
        self.assertEqual(self.call()['actor'],USER)
        self.assertEqual(self.call('',other)['actor'],SECOND)
        self.call('/logout',other)
        self.assertTrue(self.call()['connected'])

    def test_expiry(self):
        for start in (lambda:self.call('/start'),self.login):
            state = start()
            with patch.object(ps.time,'time',return_value=state['expiresAt']+1):
                self.assertFalse(self.call('/check')['connected'])
                self.assertFalse(ps._sessions)
        self.assertIn(('POST','/Sessions/Logout'),self.calls)

    def test_wrong_profile(self):
        self.me = SECOND
        self.assertFalse(self.login()['connected'])
        self.assertIn(('POST','/Sessions/Logout'),self.calls)
        self.me = None
        self.login()
        del self.cfg['users'][USER]
        self.assertFalse(self.call()['connected'])
        self.assertFalse(ps._sessions)

    def test_no_fallback(self):
        self.enabled = False
        self.assertFalse(self.call()['available'])
        self.call('/start',status=409)
        os.environ['JELLYFIN_PLAYLIST_URL']=''
        self.assertFalse(self.call()['available'])
        self.assertNotIn(('POST','/QuickConnect/Initiate'),self.calls)

    def test_server_change(self):
        self.login()
        self.calls.clear()
        self.server='different'
        self.assertFalse(self.call()['connected'])
        self.assertTrue(all(path=='/System/Info/Public' for _,path in self.calls))
        self.assertFalse(ps._sessions)

    def test_https_direct_and_replay(self):
        os.environ['JELLYFIN_PLAYLIST_URL']=''
        self.cfg['url']='https://tls.invalid/jelly'
        self.assertTrue(self.login()['connected'])
        old=self.client.get_cookie(ps.COOKIE).value
        self.call('/logout')
        self.client.set_cookie(ps.COOKIE,old,secure=True)
        self.assertFalse(self.call()['connected'])

    def test_denied_authorization(self):
        self.actor='c'*32
        self.assertFalse(self.login()['connected'])
        self.assertNotIn(self.actor,str(self.call()))
        self.assertFalse(ps._sessions)
        self.assertIn(('POST','/Sessions/Logout'),self.calls)

    def test_saved_device_no_browser(self):
        import accounts, personal_access, tempfile
        from pathlib import Path
        key=personal_access.INITIAL
        with tempfile.TemporaryDirectory() as tmp, patch.object(accounts.m,'STATE',Path(tmp)), \
                patch('personal_access.account',return_value=key), \
                patch.object(accounts,'_user',return_value={'id':'local-admin'}):
            accounts.init('temporary password here')
            self.ready=True
            start=self.client.post(BASE+'/start',base_url='https://localhost',json={'remember':True})
            self.assertEqual(start.status_code,200)
            state=self.call('/check')
            self.assertTrue(state['persistent'])
            self.assertIsNone(state['expiresAt'])
            self.assertFalse(ps._sessions)
            self.assertIsNone(self.client.get_cookie(ps.COOKIE))
            self.assertNotIn(b'access-token-',accounts._path().read_bytes())
            self.assertEqual((Path(tmp)/'jelly-link.key').stat().st_mode & 0o777,0o600)
            accounts.init()
            with patch.object(ps.time,'time',return_value=2200000000):
                entry=ps.scheduled_owner(key,USER)
                self.assertEqual(entry['actor'],USER)
                self.assertIsNone(ps.scheduled_owner(key,SECOND))
                self.assertIsNone(ps.scheduled_owner('another',USER))
                self.assertTrue(self.call(client=self.app.test_client())['connected'])
            with self.app.test_request_context('/',base_url='https://localhost'):
                ps.disconnect_current()
                self.assertEqual(ps.owner_session()['actor'],USER)
            self.fail='/Users/Me'
            self.assertFalse(self.call()['connected'])
            self.fail=''
            self.me=SECOND
            self.assertFalse(self.call()['connected'])
            self.me=None
            self.assertTrue(self.call()['connected'])
            self.call('/logout')
            self.assertFalse(ps.still_active(entry))
            self.assertIsNone(ps.scheduled_owner(key,USER))
            self.assertIn(('POST','/Sessions/Logout'),self.calls)

    def test_unlink_when_key_missing(self):
        import accounts,personal_access,tempfile
        from pathlib import Path
        key=personal_access.INITIAL
        with tempfile.TemporaryDirectory() as tmp, patch.object(accounts.m,'STATE',Path(tmp)), \
                patch('personal_access.account',return_value=key), \
                patch.object(accounts,'_user',return_value={'id':'local-admin'}):
            accounts.init('temporary password here')
            self.ready=True
            self.client.post(BASE+'/start',base_url='https://localhost',json={'remember':True})
            self.assertTrue(self.call('/check')['persistent'])
            self.fail='/Users/Me'
            self.assertTrue(self.call()['needsUnlink'])
            self.fail=''
            self.assertTrue(self.call()['connected'])
            (Path(tmp)/'jelly-link.key').unlink()
            self.assertTrue(self.call()['needsUnlink'])
            self.assertIn('locale',self.call('/logout')['reason'])
            self.assertFalse(ps.jelly_link.exists(key))
            self.assertTrue(self.call()['available'])

    def test_temporary_outage_preserves_deadline(self):
        session=self.login()
        self.assertTrue(session['connected'])
        for path in ('/Users/Me','/System/Info/Public'):
            self.fail=path
            offline=self.call()
            self.assertFalse(offline['connected'])
            self.assertFalse(offline['canPublish'])
            self.assertIsNone(offline['actor'])
            self.assertIn('Revérifier',offline['reason'])
            self.fail=''
            restored=self.call()
            self.assertTrue(restored['connected'])
            self.assertEqual(restored['expiresAt'],session['expiresAt'])
        self.me='b'*32
        self.assertFalse(self.call()['connected'])
        self.assertFalse(ps._sessions)

    def test_fail_closed(self):
        self.call('/start')
        self.fail='/QuickConnect/Connect'
        with self.assertNoLogs(level='WARNING'):
            self.assertTrue(self.call('/check')['pending'])
        self.assertEqual(self.call()['code'],'123456')
        self.fail=''
        self.login()
        self.fail='/Sessions/Logout'
        state=self.call('/logout')
        self.assertTrue(state['reason'])
        self.assertFalse(ps._sessions)
        self.assertIsNone(ps.owner_session())


if __name__=='__main__':
    unittest.main()
