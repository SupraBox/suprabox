"""Offline Flask and signed fixture tests. No network or renderer."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import bridge_agents as agents
import bridge_release
import bridge_pair
import browser_remote
import server

PAIR = '/api/v1/agents/pair'
INVITE = '/admin/agents/pair'
STATUS = '/api/v1/agents/status'
DISPLAY = '/api/v1/display'
REVOKE = '/admin/system-updates/agents/{}/revoke'


class Bridge(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.user=dict(id='local-admin',role='admin',username='Alice',provider='local')
        self.client=server.app.test_client()
        for ctx in (patch.object(server.m,'STATE',self.root),
                    patch.object(agents,'_pending',None),
                    patch.object(bridge_release,'ROOT',self.root),
                    patch.object(bridge_release,'KEY',self.root/'pub'),
                    patch.object(server.accounts,'current_user',lambda:self.user),
                    patch.object(server.accounts,'check_csrf',lambda:server.request.headers.get('X-SupraBox')=='fixture'),
                    patch.dict('os.environ',SUPRABOX_DLNA_MODE='relay'),
                    patch('module_policy.enabled',return_value=True)):
            ctx.start()
            self.addCleanup(ctx.stop)
        server.accounts.init('only synthetic data for testing')

    def post(self,path,body,credential='',scheme='https'):
        headers={'Authorization':'Bearer '+credential} if credential else {'X-SupraBox':'fixture'}
        return server.app.test_client().post(path,base_url=scheme+'://localhost',json=body,headers=headers)

    def invite(self,kind='display'):
        response=self.post(INVITE,dict(kind=kind,name='Test'))
        self.assertEqual(response.status_code,200)
        self.assertEqual(response.json['qr'],agents.bridge_qr.matrix(response.json['code']))
        self.assertTrue(response.cache_control.no_store)
        return response.json

    def exchange(self,code,kind='display'):
        return self.post(PAIR,dict(code=code,kind=kind,version='1.0.0'))

    def screen(self,token):
        return self.client.get(DISPLAY,base_url='https://localhost',headers={'Authorization':'Bearer '+token})

    def test_invitation(self):
        self.assertEqual(self.post(INVITE,{},scheme='http').status_code,403)
        self.assertEqual(self.client.post(INVITE,json={},base_url='https://localhost').status_code,403)
        self.user['role']='user'
        self.assertEqual(self.post(INVITE,{}).status_code,403)
        self.user['role']='admin'
        invite=self.invite()
        self.post(INVITE,{'cancel':invite['invitation']})
        self.assertEqual(self.exchange(invite['code']).status_code,403)
        code=self.invite()['code']
        for _ in range(5):
            self.assertEqual(self.exchange('wrong').status_code,403)
        self.assertEqual(self.exchange(code).status_code,403)
        code=self.invite()['code']
        with patch.object(agents.time,'monotonic',return_value=time.monotonic()+181):
            self.assertEqual(self.exchange(code).status_code,403)
        # Regression vector verified independently with ReportLab, byte mode, mask zero.
        self.assertEqual(hashlib.sha256(''.join(agents.bridge_qr.matrix('ABC23456')).encode()).hexdigest(),
                         '3fae9cd4b7ea0255e9a4592670ad83fd7823ffbf9311a5c1b78b7356126bc0bb')

    def test_upgrade_announcement(self):
        with patch.object(bridge_pair.http.client,'HTTPSConnection') as conn:
            client=conn.return_value
            client.getresponse.return_value.status=302
            self.assertFalse(bridge_pair.announce('example.invalid',443,'Bearer fake'))
            client.request.assert_called_once()
            self.assertEqual(client.request.call_args.args[:2],('POST','/api/v1/agents/status'))
            self.assertEqual(json.loads(client.request.call_args.args[2]),{'version':'1.4.4-alpha.3'})
            client.close.assert_called_once()

    def test_tv_view_controls(self):
        path='/api/player/tv'
        def get():
            return self.client.get(path,base_url='https://localhost')
        def screen(agent):
            return self.client.get(DISPLAY,base_url='https://localhost',headers={
                'Authorization':'Bearer '+agent['credential'],'X-SupraBox-Display':'state'})
        self.assertEqual(get().json,dict(available=False,online=False,view='immersif'))
        self.assertEqual(self.post(path,{'view':'paroles'}).status_code,409)
        display=self.exchange(self.invite()['code']).json
        self.assertEqual(get().json,dict(available=True,power=dict(idle=2,eco=10,cec=False),online=False,view='immersif'))
        self.assertEqual(self.client.post(path,json={'view':'paroles'},base_url='https://localhost').status_code,403)
        self.assertEqual(self.post(path,{'view':'paroles'},scheme='http').status_code,403)
        for obj in ({'view':[]},{'view':'unknown'},{'view':'paroles','owner':'another'}):
            self.assertEqual(self.post(path,obj).status_code,400)
        revisions=set()
        for view in ('audiophile','paroles','paroles','immersif'):
            response=self.post(path,{'view':view})
            self.assertEqual(response.status_code,200)
            self.assertEqual(response.json['view'],view)
            tv=screen(display)
            self.assertFalse(tv.json['active'])
            self.assertEqual(tv.json['tvView'],view)
            revisions.add(tv.json['tvRevision'])
            self.assertEqual(screen(display).json['tvRevision'],tv.json['tvRevision'])
            self.assertEqual(get().json,dict(available=True,power=dict(idle=2,eco=10,cec=False),online=True,view=view))
        self.assertEqual(len(revisions),4)
        power=dict(idle=1,eco=3,cec=True)
        for bad in (None, {}, dict(power,idle=True), dict(power,eco=1), dict(power,cec=1), dict(power,eco=1441)):
            self.assertEqual(self.post(path,{'power':bad}).status_code,400)
        self.assertEqual(self.post(path,{'power':power}).json['power'],power)
        self.assertEqual(screen(display).json['tvPower'],power)
        self.assertEqual(get().json['power'],power)
        self.assertEqual(self.post(path,{'power':dict(power,avr=1)}).status_code,400)
        avr_only=dict(power,cec=False,avr=True)
        self.assertEqual(self.post(path,{'power':avr_only}).json['power'],avr_only)
        self.assertEqual(get().json['power'],avr_only)
        self.assertEqual(self.post(path,{'power':dict(power,avr=False)}).json['power'],power)
        self.assertEqual(tv.json['tvAccent'],'green')
        for bad in ({}, {'accent':[]}, {'accent':'#123456'}, {'accent':'red','owner':'other'}):
            self.assertEqual(self.post(path,bad).status_code,400)
        self.assertEqual(self.post(path,{'accent':'orange'}).status_code,200)
        updated=screen(display).json
        self.assertEqual(updated['tvAccent'],'orange')
        self.assertEqual(updated['tvRevision'],tv.json['tvRevision'])
        self.assertEqual(self.post(path,{'view':'audiophile','accent':'blue'}).status_code,200)
        self.assertEqual(screen(display).json['tvAccent'],'blue')
        self.user['id']='other-admin'
        self.assertFalse(get().json['available'])
        self.assertEqual(self.post(path,{'view':'paroles'}).status_code,409)
        self.user['id']='local-admin'
        self.user['role']='user'
        self.assertEqual(get().status_code,403)
        self.assertEqual(self.post(path,{'view':'paroles'}).status_code,403)
        self.user['role']='admin'
        self.post(REVOKE.format(display['id']),{})
        self.assertFalse(get().json['available'])
        self.assertEqual(screen(display).status_code,403)

    def test_isolation(self):
        code=self.invite()['code']
        self.assertEqual(self.exchange(code,'bridge').status_code,403)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses=list(pool.map(self.exchange,[code,code]))
        self.assertEqual(sorted(r.status_code for r in responses),[200,403])
        display=next(r.json for r in responses if r.status_code==200)
        token=display['credential']
        relay=self.exchange(self.invite('bridge')['code'],'bridge').json
        self.assertEqual(self.screen(relay['credential']).status_code,403)
        self.assertEqual(self.post('/api/v1/relay/poll',{},token).status_code,403)
        self.assertEqual(self.post(STATUS,dict(version='1.0.0',capabilities=[]),token).status_code,400)
        self.assertEqual(self.post(STATUS,dict(version='1.0.0'),token).json['kind'],'display')
        self.assertEqual(self.post(STATUS,dict(version='1.0.0'),relay['credential']).json['kind'],'bridge')
        self.assertEqual(self.screen(token).json,dict(track=None))
        track=dict(title='Titre',artist='Test',duration=45,position=10,playing=True)
        device=dict(uid='local-admin',sid='test',until=time.monotonic()+60,track=dict(track,private='SECRET'))
        with patch.dict(browser_remote.shared._rooms,{'local-admin':dict(owner='device')}), \
             patch.dict(browser_remote._devices,device=device),patch.object(browser_remote,'_sessions',return_value={'test'}):
            self.assertEqual(self.screen(token).json,dict(track=None))
            device['uid']='another'
            self.assertIsNone(self.screen(token).json['track'])
        for obj in (display,relay):
            self.assertEqual(self.post(REVOKE.format(obj['id']),{}).status_code,204)
            self.assertEqual(self.post(STATUS,dict(version='1.0.0'),obj['credential']).status_code,403)
        self.assertEqual(self.screen(token).status_code,403)

    def test_linux_helper(self):
        path=self.root/'credential'
        args=('https://core.invalid','bridge','1.0.0',path,'ABC23456XY')
        with patch.object(bridge_pair.http.client,'HTTPSConnection') as conn:
            reply=conn.return_value.getresponse.return_value
            reply.status=302
            self.assertRaises(ValueError,bridge_pair.pair,*args)
            self.assertFalse(path.exists())
            reply.status=200
            value='a'*32+'.'+'b'*64
            reply.read.return_value=json.dumps(dict(capabilities=['dlna-relay'],credential=value))
            bridge_pair.pair(*args)
            self.assertEqual(path.read_text().strip(),value)
            self.assertEqual(path.stat().st_mode & 0o777,0o600)
            self.assertRaises(FileExistsError,bridge_pair.pair,*args)
            self.assertEqual(conn.call_count,2)

    def test_update(self):
        key=Ed25519PrivateKey.generate()
        bridge_release.KEY.write_bytes(key.public_key().public_bytes_raw())
        data=b'fixture'
        meta=dict(kind='bridge',channel='stable',version='2.0.0',expires=int(time.time())+600,
                  sha256=hashlib.sha256(data).hexdigest())
        def sign():
            raw=json.dumps(meta).encode()
            (self.root/'bridge-stable.json').write_bytes(raw)
            (self.root/'bridge-stable.sig').write_bytes(key.sign(raw))
        def verify():
            return bridge_release.release('bridge','stable','1.0.0')
        sign()
        artifact=self.root/'bridge-stable.bin'
        artifact.write_bytes(data)
        self.assertEqual(verify(),dict(verified=True,status='available',latest='2.0.0'))
        artifact.write_bytes(b'changed')
        self.assertFalse(verify()['verified'])
        artifact.write_bytes(data)
        (self.root/'bridge-stable.sig').write_bytes(b'0'*64)
        self.assertFalse(verify()['verified'])
        for change in (dict(kind='display'),dict(kind='bridge',expires=0)):
            meta.update(change)
            sign()
            self.assertFalse(verify()['verified'])


if __name__=='__main__':
    unittest.main()
