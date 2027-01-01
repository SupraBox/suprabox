"""Offline admin registration fixture, real Flask sessions and task locks."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import server
import admin_beta as beta

if beta.bp.name not in server.app.blueprints:
    server.app.register_blueprint(beta.bp)


class AdminBeta(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
            path = root/name
            path.mkdir()
            context = patch.object(beta.m,name,path)
            context.start()
            self.addCleanup(context.stop)
        self.password = 'synthetic account for storage'
        env=patch.dict('os.environ',SUPRABOX_PASSWORD=self.password)
        env.start()
        self.addCleanup(env.stop)
        server.accounts.init(self.password)
        (beta.m.STATE/'worker.lock').touch()
        self.admin = self.login('admin')
        self.task = dict(name='index',enabled=True,interval=3600,first=int(time.time()))

    def post(self, client, url, data):
        csrf = client.get('/auth/session').json['csrf']
        return client.post(url,json=data,headers={'X-SupraBox':csrf})

    def login(self, username):
        client = server.app.test_client()
        self.assertEqual(self.post(client,'/auth/login',dict(username=username,password=self.password)).status_code,200)
        return client

    def test_rights(self):
        self.post(self.admin,'/admin/users',dict(action='create',username='listener',password=self.password))
        member = self.login('listener')
        for path in ['/admin/schedule','/admin/recovery','/static/admin-beta.js','/static/admin-beta.css']:
            self.assertEqual(server.app.test_client().get(path).status_code,401)
            self.assertEqual(member.get(path).status_code,403)
            with self.admin.get(path) as result:
                self.assertEqual(result.status_code,200)
        self.assertEqual(self.post(member,'/admin/schedule',self.task).status_code,403)
        self.assertEqual(self.admin.post('/admin/schedule',json=self.task).status_code,403)
        self.assertEqual(self.post(self.admin,'/admin/recovery',{}).status_code,405)
        self.assertEqual(self.admin.get('/admin/schedule').json['tasks'],{})

    def test_recovery(self):
        with patch.object(beta.m,'TARGET','direct'):
            view = self.admin.get('/admin/recovery').json
            self.assertEqual(view,dict(state=True,tools=True,volumes=dict(inbox=True,archive=True,library=True)))
            (beta.m.STATE/'worker.lock').unlink()
            self.assertFalse(self.admin.get('/admin/recovery').json['state'])

    def test_validation(self):
        for change in [dict(name='restore'),dict(interval=10),dict(enabled='false'),dict(first=-1),
                       dict(apply=True),dict(owner='someone'),dict(first=True)]:
            self.assertEqual(self.post(self.admin,'/admin/schedule',dict(self.task,**change)).status_code,400)

    def test_tick(self):
        r = self.post(self.admin,'/admin/schedule',self.task)
        self.assertNotIn('owner',r.json['tasks']['index'])
        with beta.lib.operations:
            self.assertIsNone(beta._scheduler().tick())
        with patch.object(beta.lib,'refresh') as refresh:
            self.assertEqual(beta._scheduler().tick()['status'],'done')
            refresh.assert_called_once()
        self.assertIn('finished',self.admin.get('/admin/schedule').json['tasks']['index'])
        self.assertEqual(self.post(self.admin,'/admin/schedule',dict(self.task,enabled=False)).status_code,200)
        self.assertIsNone(beta._scheduler().tick())

    def test_audio_default(self):
        scheduler=beta._scheduler()
        scheduler.clock=lambda:100
        scheduler.install_defaults()
        task=self.admin.get('/admin/schedule').json['tasks']['audio']
        self.assertTrue(task['enabled'])
        self.assertEqual(task['next'],21700)
        with patch.object(beta.lib,'data',dict(time=1,files={})), \
                patch.object(beta.playlist_audio,'pending',return_value=[]) as pending, \
                patch.object(beta.playlist_audio,'start') as start:
            scheduler.clock=lambda:21700
            with beta.lib.operations:
                self.assertIsNone(scheduler.tick())
            self.assertEqual(scheduler.tick()['status'],'done')
            start.assert_not_called()
            pending.return_value=[{'id':'new'}]
            scheduler.clock=lambda:43300
            self.assertEqual(scheduler.tick()['status'],'done')
            start.assert_called_once_with(pending.return_value,background=True)
        self.assertEqual(self.post(self.admin,'/admin/schedule',dict(self.task,name='audio',enabled=False)).status_code,200)
        beta._scheduler().install_defaults()
        self.assertFalse(self.admin.get('/admin/schedule').json['tasks']['audio']['enabled'])
        with self.admin.get('/settings?section=schedule') as page:
            self.assertIn(b'audioCheck',page.data)

    def test_health(self):
        self.post(self.admin,'/admin/schedule',dict(self.task,name='health'))
        with patch.object(beta.lib,'albums',{}), patch.object(beta.lib,'data',dict(time=1,errors=[],files={})), \
                patch.object(beta.health_ui,'organization',return_value={}), patch.object(beta.health_ui.insights,'record'):
            self.assertEqual(beta._scheduler().tick()['status'],'done')
        self.assertTrue((beta.m.STATE/'health.json').is_file())
        self.assertFalse(beta.health_ui.state['running'])
        self.assertFalse(beta.lib.operations.locked())

    def test_start_once(self):
        with patch.object(beta,'_worker',None),patch.object(beta.threading,'Thread') as thread:
            beta.start()
            beta.start()
            thread.return_value.start.assert_called_once()


if __name__ == '__main__':
    unittest.main()
