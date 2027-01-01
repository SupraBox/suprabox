"""Offline update inventory and per-agent isolation using synthetic state."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import server
import system_updates as updates

URL = '/admin/system-updates'


class Updates(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.catalog = self.root/'catalog.json'
        self.admin = dict(id='fixture',role='admin',username='test',provider='local')
        self.client = server.app.test_client()
        self.client.headers = {'X-SupraBox':'demo'}
        for obj,key,value in (
                (updates.pipeline,'STATE',self.root),
                (updates,'CATALOG',self.catalog),
                (server.accounts,'current_user',lambda:self.admin),
                (server.accounts,'check_csrf',lambda:server.request.headers.get('X-SupraBox')=='demo'),
                (updates.dependencies,'installed',lambda:{'Flask':'3.0','ffmpeg':'1:5.1-1'}),
                (updates.dependencies,'latest',{}),
                (updates.dependencies,'checked',0),
                (updates.dependencies,'debian',lambda:{'ffmpeg':'1:5.1-1'}),
                (updates.dependencies,'pypi',lambda name:'3.1' if name=='Flask' else None)):
            mock = patch.object(obj,key,value)
            mock.start()
            self.addCleanup(mock.stop)

    def post(self,body,url=URL):
        return self.client.post(url,json=body,headers=self.client.headers)

    def test_permissions(self):
        revoke = URL+'/agents/demo/revoke'
        for path in (URL,revoke):
            self.assertEqual(self.client.post(path,json={}).status_code,403)
        self.admin['role']='user'
        self.assertEqual(self.client.get(URL).status_code,403)
        self.assertEqual(self.post({'refresh':True}).status_code,403)
        self.assertEqual(self.post({},revoke).status_code,403)
        self.admin=None
        self.assertEqual(self.client.get(URL).status_code,401)
        self.assertFalse((self.root/'system-updates.sqlite3').exists())

    def test_channels(self):
        for suffix,allowed in [('',{'stable','beta','dev'}),('-beta.1',{'beta','dev'}),
                               ('-rc.2',{'beta','dev'}),('-alpha.3',{'dev'}),('-dev.1',{'dev'})]:
            version='1.4.4'+suffix
            self.assertEqual({k for k in updates.CHANNELS if updates.channel_version(k,version)},allowed)
        self.catalog.write_text('{"beta":"1.4.4-alpha.3","stable":"1.4.4-beta.1"}')
        self.assertEqual(updates.releases(),{})
        with patch.object(updates,'snapshot',return_value=('beta',0,'{"suprabox":{"beta":"1.4.4-alpha.3"}}',[])):
            self.assertIsNone(self.client.get(URL).json['components'][0]['latest'])

    def test_explicit_checks_only(self):
        with patch.object(updates,'refresh') as refresh:
            data=self.client.get(URL).json
            self.assertFalse((self.root/'system-updates.sqlite3').exists())
            self.assertIsNone(data['checkedAt'])
            self.assertEqual(data['channel'],'stable')
            self.assertEqual(data['agents'],[])
            self.assertEqual(data['components'][0]['status'],'unknown')
            for body in ({'channel':'edge'},{'refresh':1},{'install':True},{'refresh':True,'channel':'beta'},[]):
                self.assertEqual(self.post(body).status_code,400)
            self.assertEqual(self.post({'channel':'beta'}).json['channel'],'beta')
            refresh.assert_not_called()
        self.catalog.write_text('{"stable":"0.0.1","beta":"99.0.0-beta.1","dev":"not-a-version"}')
        data=self.post({'refresh':True}).json
        self.assertIsInstance(data['checkedAt'],int)
        self.assertEqual([x['status'] for x in data['components']],['available','available','current'])
        self.assertEqual(self.client.get(URL).json,data)
        self.assertEqual(self.post({'channel':'stable'}).json['components'][0]['status'],'current')
        self.assertIsNone(self.post({'channel':'dev'}).json['components'][0]['latest'])
        self.catalog.write_text('bad')
        self.assertEqual(self.post({'refresh':True}).json['components'][0]['status'],'unknown')
        with updates.dependencies.lock:
            self.assertEqual(self.post({'refresh':True}).status_code,409)

    def test_agent_isolation(self):
        with self.assertRaises(ValueError):
            updates.register_agent('Fake','1.0.0',['admin'])
        a,ka=updates.register_agent('A','1.0.0',['health'])
        b,kb=updates.register_agent('B','1.0.0',['inventory'])
        self.assertFalse(updates.heartbeat(a,kb,'2.1.0'))
        self.assertFalse(updates.heartbeat(b,ka,'2.1.0'))
        self.assertFalse(self.client.get(URL).json['agents'][0]['online'])
        self.assertTrue(updates.heartbeat(a,ka,'2.1.0'))
        result=self.client.get(URL)
        self.assertNotIn(ka.encode(),result.data)
        self.assertNotIn(b'digest',result.data)
        self.assertEqual(result.json['agents'][0],dict(id=a,name='A',version='2.1.0',
                                                       capabilities=['health'],online=True))
        later=updates.time.time()+121
        with patch.object(updates.time,'time',return_value=later):
            self.assertFalse(self.client.get(URL).json['agents'][0]['online'])
        self.assertEqual(self.post({},URL+'/agents/'+a+'/revoke').status_code,204)
        self.assertFalse(updates.heartbeat(a,ka,'2.1.0'))
        self.assertTrue(updates.heartbeat(b,kb,'2.1.0'))
        self.assertEqual(len(self.client.get(URL).json['agents']),1)
        path=self.root/'system-updates.sqlite3'
        self.assertEqual(path.stat().st_mode & 0o777,0o600)
        self.assertNotIn(kb.encode(),path.read_bytes())


if __name__=='__main__':
    unittest.main()
