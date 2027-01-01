"""Synthetic Flask clients. No provider, external services or real state."""
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest
from pathlib import Path
from unittest.mock import patch

from flask import Flask, jsonify

import accounts as a
import auth_ui
import pipeline as m

PASSWORD = 'synthetic local account'
ISSUER = 'https://auth.example.invalid'
POLICY = dict(autoCreate=True, syncRoles=True, allowedGroup='music', adminGroup='staff')


def session(client):
    return client.get('/auth/session').json


def post(client, route='/admin/users', **data):
    return client.post(route, json=data, headers={'X-SupraBox': session(client)['csrf']})


def login(client, username='admin', password=PASSWORD):
    return post(client, '/auth/login', username=username, password=password)


class Accounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        state = patch.object(m, 'STATE', Path(tmp.name))
        state.start()
        self.addCleanup(state.stop)
        env=patch.dict('os.environ',SUPRABOX_PASSWORD=PASSWORD)
        env.start()
        self.addCleanup(env.stop)
        a.init(PASSWORD.encode())
        auth_ui._attempts.clear()
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(auth_ui.bp)
        self.client = app.test_client

        @app.get('/callback')
        def callback():
            try:
                return jsonify(a.login_oidc(**self.claims))
            except PermissionError:
                return '', 403

        self.admin = self.client()
        self.assertEqual(login(self.admin).status_code, 200)

    def oidc(self, browser, **changes):
        self.claims = dict(issuer=ISSUER, subject='abc', username='listener',
                           groups=['music', 'staff'], policy=POLICY)
        self.claims.update(changes)
        return browser.get('/callback')

    def create(self, name='demo', role='user'):
        r = post(self.admin, action='create', username=name, password=PASSWORD, role=role)
        self.assertEqual(r.status_code, 200)
        return next(u['id'] for u in r.json['users'] if u['username'] == name)

    def test_profile_fade(self):
        route = '/api/player/fade'
        member, other = self.client(), self.client()
        self.assertEqual(self.oidc(member).status_code, 200)
        self.assertEqual(session(member)['user']['fadeSeconds'], 0)
        self.assertEqual(member.post(route, json=dict(fadeSeconds=4)).status_code, 403)
        for invalid in (-1, 13, True, 2.5, '4'):
            self.assertEqual(post(member, route, fadeSeconds=invalid).status_code, 400)
        self.assertEqual(post(member, route, uid='local-admin', fadeSeconds=4).status_code, 400)
        self.assertEqual(post(member, route, fadeSeconds=12).status_code, 204)
        self.assertEqual(self.oidc(other).status_code, 200)
        self.assertEqual(session(other)['user']['fadeSeconds'], 12)
        self.assertEqual(session(self.admin)['user']['fadeSeconds'], 0)
        self.assertEqual(post(other, route, fadeSeconds=0).status_code, 204)
        self.assertEqual(session(member)['user']['fadeSeconds'], 0)

    def test_language_scope(self):
        admin, member = self.client(), self.client()
        route = '/api/language'
        login(admin)
        self.assertEqual(admin.get(route).json, dict(default='auto',profile='inherit',admin=True))
        post(admin,action='create',username='reader',password=PASSWORD)
        login(member,username='reader')
        self.assertEqual(post(admin, route, default='fr',profile='en').status_code,200)
        self.assertEqual(member.get(route).json,dict(default='fr',profile='inherit',admin=False))
        self.assertEqual(self.client().get(route).json,dict(default='fr',profile='inherit',admin=False))
        self.assertEqual(self.client().post(route,json=dict(default='en')).status_code,403)
        self.assertEqual(post(member,route,default='en',profile='auto').status_code,403)
        self.assertEqual(member.post(route,json=dict(profile='auto')).status_code,403)
        self.assertEqual(post(member,route,profile='de').status_code,400)
        self.assertEqual(post(member,route,profile='auto').json['profile'],'auto')
        a.init()
        login(member,username='reader')
        login(admin)
        self.assertEqual(admin.get(route).json['profile'],'en')
        self.assertEqual(member.get(route).json,dict(default='fr',profile='auto',admin=False))
        self.assertEqual(post(member,route,profile='inherit').json['profile'],'inherit')

    def test_delete_local(self):
        uid = self.create('demo')
        browser = self.client()
        login(browser, 'demo')
        args = dict(action='delete', id=uid, confirmName='demo')
        self.assertEqual(post(browser, **args).status_code,403)
        self.assertEqual(self.admin.post('/admin/users', json=args).status_code,403)
        self.assertEqual(post(self.admin, action='delete', id=uid).status_code,400)
        self.assertEqual(post(self.admin, **dict(args,confirmName='Demo')).status_code,409)
        with a._db(True) as db:
            db.execute("INSERT INTO jelly_links VALUES (?, 'fixture', x'01')",(uid,))
        self.assertEqual(post(self.admin, **args).status_code,200)
        self.assertIsNone(session(browser)['user'])
        with a._db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM jelly_links WHERE uid=?',(uid,)).fetchone())
        self.assertEqual(login(browser,'demo').status_code,401)
        self.assertNotEqual(uid,self.create('demo'))
        self.assertEqual(post(self.admin, **args).status_code,400)

    def test_delete_protection(self):
        uid = self.create('second','admin')
        self.assertEqual(post(self.admin, action='delete',id='local-admin',confirmName='admin').status_code,409)
        self.assertEqual(post(self.admin, action='delete',id=uid,confirmName='second').status_code,200)
        other = self.client()
        self.assertEqual(self.oidc(other).status_code,200)
        target=session(other)['user']
        self.assertEqual(post(other,action='delete',id='local-admin',confirmName='admin').status_code,409)
        self.assertEqual(post(self.admin,action='delete',id=target['id'],confirmName=target['username']).status_code,409)
        self.assertTrue(session(self.admin)['user'])
        uid=self.create('linked')
        self.assertEqual(post(self.admin,action='link',id=uid,issuer=ISSUER,subject='linked').status_code,200)
        self.assertEqual(post(self.admin,action='delete',id=uid,confirmName='linked').status_code,409)

    def test_missing_initial_password(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(m, 'STATE', Path(tmp)):
            for bad in ['', 'short']:
                with self.assertRaises(ValueError):
                    a.init(bad)
            a.init('é'*8)
            self.assertEqual(login(self.client(), password='é'*8).status_code, 200)

    def test_concurrent_last_admin(self):
        uid = self.create('backup', 'admin')
        other = self.client()
        login(other, 'backup')
        ready = Barrier(2)

        def disable(browser, own):
            token = session(browser)['csrf']
            ready.wait(timeout=5)
            return browser.post('/admin/users', json=dict(action='disable', id=own),
                                headers={'X-SupraBox': token}).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(disable, self.admin, 'local-admin'), pool.submit(disable, other, uid)]
            self.assertEqual(sorted(job.result() for job in jobs), [200, 409])
        self.assertEqual(sum(bool(session(c)['user']) for c in (self.admin, other)), 1)

    def test_initial_migration(self):
        self.assertIsNone(a.current_user())
        self.assertEqual(session(self.admin)['user']['id'], 'local-admin')
        self.assertEqual(a._path().stat().st_mode & 0o777, 0o600)
        self.assertNotIn(PASSWORD.encode(), a._path().read_bytes())
        self.assertEqual(self.admin.get('/admin/users').json['users'][0]['provider'], 'local')
        new = 'synthetic replacement'
        self.assertEqual(post(self.admin, action='password', id='local-admin', password=new).status_code, 200)
        self.assertIsNone(session(self.admin)['user'])
        a.init(PASSWORD)
        self.assertEqual(login(self.admin).status_code, 401)
        self.assertEqual(login(self.admin, password=new).status_code, 200)
        a.init('')
        self.assertIsNone(session(self.admin)['user'])

    def test_session_boundaries(self):
        left, right = self.client(), self.client()
        self.assertEqual(left.get('/admin/users').status_code, 401)
        self.assertEqual(left.post('/auth/login', json={}).status_code, 403)
        token = session(left)['csrf']
        r = login(left)
        self.assertNotEqual(token, r.json['csrf'])
        self.assertIn('HttpOnly', r.headers['Set-Cookie'])
        self.assertIn('SameSite=Lax', r.headers['Set-Cookie'])
        self.assertEqual(r.headers['Cache-Control'], 'no-store')
        login(right)
        self.assertEqual(right.post('/admin/users', headers={'X-SupraBox': r.json['csrf']},
                                    json=dict(action='revoke', id='local-admin')).status_code, 403)
        stolen = left.get_cookie('suprabox-local').value
        self.assertEqual(left.post('/auth/logout', headers={'X-SupraBox': token}).status_code, 403)
        self.assertIsNone(post(left, '/auth/logout').json['user'])
        left.set_cookie('suprabox-local', stolen)
        self.assertIsNone(session(left)['user'])
        self.assertTrue(session(right)['user'])
        with patch.object(a.time, 'time', return_value=10**10):
            self.assertIsNone(session(right)['user'])
        secure = self.client().get('/auth/session', base_url='https://example.invalid')
        self.assertIn('__Host-suprabox=', secure.headers['Set-Cookie'])
        self.assertIn('Secure', secure.headers['Set-Cookie'])

    def test_last_local_admin(self):
        self.oidc(self.client())
        for action in ['disable', 'role']:
            self.assertEqual(post(self.admin, action=action, role='user', id='local-admin').status_code, 409)
        self.assertEqual(post(self.admin, action='delete', id='local-admin').status_code, 400)
        uid = self.create('backup', 'admin')
        self.assertEqual(post(self.admin, action='disable', id=uid).status_code, 200)
        self.assertEqual(post(self.admin, action='disable', id='local-admin').status_code, 409)
        self.assertEqual(post(self.admin, action='enable', id=uid).status_code, 200)
        self.assertEqual(post(self.admin, action='role', id='local-admin', role='user').status_code, 200)
        self.assertIsNone(session(self.admin)['user'])
        self.assertEqual(login(self.admin, 'backup').status_code, 200)

    def test_revocation_and_disabled(self):
        uid = self.create()
        x, y = self.client(), self.client()
        for action in ['revoke', 'role', 'disable']:
            for browser in (x, y):
                self.assertEqual(login(browser, 'demo').status_code, 200)
                if action == 'revoke':
                    self.assertEqual(browser.get('/admin/users').status_code, 403)
                    self.assertEqual(post(browser, action='role', id=uid, role='admin').status_code, 403)
            self.assertEqual(post(self.admin, action=action, id=uid, role='admin').status_code, 200)
            for browser in (x, y):
                self.assertIsNone(session(browser)['user'])
        self.assertEqual(login(x, 'demo').status_code, 401)

    def test_oidc_groups(self):
        x, y = self.client(), self.client()
        self.assertEqual(self.oidc(x, username='ADMIN').status_code, 403)
        self.assertEqual(self.oidc(x, policy=dict(POLICY, autoCreate=False)).status_code, 403)
        account = self.oidc(x).json
        self.assertEqual(account['role'], 'admin')
        self.assertEqual(self.oidc(y, issuer=ISSUER+'/other').status_code, 403)
        self.assertEqual(self.oidc(y, subject='other').status_code, 403)
        same = self.oidc(y, username='renamed', groups=['music']).json
        self.assertEqual(same['id'], account['id'])
        self.assertEqual(same['role'], 'user')
        self.assertIsNone(session(x)['user'])
        with a._db(True) as db:
            db.execute("INSERT INTO jelly_links VALUES (?,'test',x'AB')",(same['id'],))
        self.assertEqual(self.oidc(x, groups=['staff']).status_code, 403)
        with a._db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM jelly_links').fetchone())
        self.assertIsNone(session(y)['user'])
        self.assertEqual(self.oidc(x, groups='music').status_code, 403)
        self.assertEqual(self.oidc(x, policy=dict(POLICY, syncRoles=False)).json['role'], 'user')
        self.assertEqual(post(self.admin, action='disable', id=same['id']).status_code, 200)
        self.assertEqual(self.oidc(y).status_code, 403)
        self.assertIsNone(session(x)['user'])

    def test_unlink_jellyfin(self):
        with a._db(True) as db:
            db.execute("INSERT INTO jelly_links VALUES ('local-admin','test',x'AB')")
        self.assertEqual(post(self.admin, action='unlinkJellyfin', id='local-admin').status_code,200)
        with a._db() as db:
            self.assertFalse(db.execute('SELECT 1 FROM jelly_links').fetchone())
        self.assertTrue(session(self.admin)['user'])

    def test_links(self):
        access = dict(POLICY, autoCreate=False)
        x = self.client()
        uid = self.create()
        link = dict(action='link', issuer=ISSUER, subject='abc')
        self.assertEqual(post(self.admin, id='local-admin', **link).status_code, 400)
        self.assertEqual(post(self.admin, id=uid, **link).status_code, 200)
        self.assertEqual(post(self.admin, username='other', **link).status_code, 409)
        self.assertEqual(self.oidc(x, policy=access).json,
                         dict(id=uid, username='demo', provider='oidc', role='user'))
        self.assertEqual(post(self.admin, id=uid, action='role', role='admin').status_code, 409)
        self.assertEqual(post(self.admin, id=uid, action='unlink').status_code, 200)
        self.assertIsNone(session(x)['user'])
        self.assertEqual(self.oidc(x, policy=access).status_code, 403)
        result = post(self.admin, username='approved', **link)
        self.assertNotIn(ISSUER, result.text)
        self.assertNotIn('password', result.text)
        self.assertEqual(self.oidc(x, policy=access).json['username'], 'approved')

    def test_invalid_inputs(self):
        for name in [' admin', 'bad\nname', None, '']:
            self.assertEqual(post(self.admin, action='create', username=name, password=PASSWORD).status_code, 400)
        self.assertEqual(post(self.admin, action='create', username='ADMIN', password=PASSWORD).status_code, 409)
        self.assertEqual(post(self.admin, action='create', username='guest', password='short').status_code, 400)
        x = self.client()
        for _ in range(10):
            self.assertEqual(login(x, password='').status_code, 401)
        self.assertEqual(login(x).status_code, 429)


if __name__ == '__main__':
    unittest.main()
