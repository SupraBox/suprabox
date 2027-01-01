"""Stage the proposed permission rules in an isolated Flask app, with real local sessions."""
from pathlib import Path
import sys
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch
from flask import Flask
import access_policy
import accounts
import auth_ui
import listen_history
import music_radio
import pipeline
import shared_playlists
from test_accounts import login,post,session,PASSWORD

READ = ['/api/listens','/api/playlists/shared','/api/playlists/shared/<key>']
WRITE = ['/api/listens','/api/listens/consent','/api/listens/clear','/api/listens/flush',
         '/api/music/radio','/api/music/recommendations','/api/playlists/shared']


class Routes(unittest.TestCase):
    @patch.dict('os.environ',SUPRABOX_PASSWORD=PASSWORD)
    def test_control(self):
        permissions = {(method,rule):access_policy.MEMBER for method,rules in [('GET',READ),('POST',WRITE)] for rule in rules}
        with tempfile.TemporaryDirectory() as tmp,patch.object(pipeline,'STATE',Path(tmp)), \
                patch.dict(sys.modules,oidc_auth=SimpleNamespace(enabled=lambda:False)), patch.dict(access_policy.ROUTES,permissions):
            accounts.init(PASSWORD)
            app = Flask(__name__)
            app.testing = True
            app.before_request(access_policy.guard)
            for bp in (auth_ui.bp,listen_history.bp,music_radio.bp,shared_playlists.bp):
                app.register_blueprint(bp)
            admin = app.test_client()
            member = app.test_client()
            for method,rule in permissions:
                self.assertEqual(member.open(rule,method=method).status_code,401)
            self.assertEqual(login(admin).status_code,200)
            result = post(admin,action='create',username='listener',password=PASSWORD,role='user')
            uid = next(u['id'] for u in result.json['users'] if u['username']=='listener')
            self.assertEqual(login(member,'listener').status_code,200)
            for path in WRITE:
                self.assertEqual(member.post(path,json={}).status_code,403)
            csrf = session(admin)['csrf']
            consent = dict(service='history',enabled=True)
            self.assertEqual(member.post('/api/listens/consent',json=consent,headers={'X-SupraBox':csrf}).status_code,403)
            self.assertEqual(post(member,'/api/listens/consent',**consent).status_code,204)
            self.assertFalse(admin.get('/api/listens').json['enabled']['history'])
            self.assertTrue(member.get('/api/listens').json['enabled']['history'])
            ref = post(member,'/api/playlists/shared',action='create',name='Private').json
            self.assertEqual(admin.get('/api/playlists/shared/'+ref['id']).status_code,404)
            self.assertEqual(post(admin,action='disable',id=uid).status_code,200)
            self.assertEqual(member.get('/api/listens').status_code,401)


if __name__=='__main__':
    unittest.main()
