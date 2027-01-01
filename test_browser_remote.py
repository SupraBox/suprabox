"""Authenticated Flask clients with a disposable accounts database."""
import unittest
from unittest.mock import patch
from flask import Flask
import access_policy
import auth_ui
import browser_remote as remote
import test_accounts as fixtures

PATH = '/api/player/browsers'


class BrowserRemote(unittest.TestCase):
    def setUp(self):
        fixtures.Accounts.setUp(self)
        fixtures.Accounts.create(self)
        app = Flask(__name__)
        app.testing = True
        app.register_blueprint(auth_ui.bp)
        app.register_blueprint(remote.bp)
        app.before_request(access_policy.guard)
        self.create = app.test_client
        self.target, self.phone = self.member(), self.member()
        remote._outputs.clear()
        remote._devices.clear()
        remote.shared._rooms.clear()
        self.share = self.post(self.target, 'share', name='Salon', state='paused').json
        self.key = self.share['id']

    def member(self):
        client = self.create()
        self.assertEqual(fixtures.login(client,'demo').status_code,200)
        return client

    def post(self, client, action, **data):
        return fixtures.post(client, PATH, action=action, **data)

    def test_isolation(self):
        self.assertEqual(self.create().post(PATH,json={}).status_code,401)
        self.assertEqual(self.phone.post(PATH,json={'action':'list'}).status_code,403)
        other = self.create()
        fixtures.login(other)
        self.assertEqual(self.post(other,'list').json['outputs'],[])
        self.assertEqual(self.post(other,'command',id=self.key,verb='play').status_code,404)
        self.assertEqual(self.post(self.phone,'close',**self.share).status_code,404)
        self.assertEqual(self.post(self.target,'close',id=self.key).status_code,404)
        self.assertEqual(self.post(self.phone,'command',id=self.key,verb='cast').status_code,400)
        self.assertEqual(self.post(self.phone,'list').json['outputs'],[dict(id=self.key,name='Salon',state='paused')])
        self.assertEqual(self.post(self.target,'close',**self.share).status_code,200)
        self.assertFalse(self.post(self.phone,'list').json['outputs'])

    def test_reload(self):
        ticket = dict(id=self.key,ticket=self.share['ticket'],state='empty')
        self.assertEqual(self.post(self.phone,'resume',**ticket).status_code,404)
        self.assertEqual(self.post(self.target,'resume',id=self.key,state='empty').status_code,404)
        self.post(self.phone,'command',id=self.key,verb='next')
        resumed = self.post(self.target,'resume',**ticket).json
        self.assertEqual((resumed['id'],resumed['name']),(self.key,'Salon'))
        self.assertEqual(self.post(self.target,'resume',**ticket).status_code,404)
        self.assertEqual(self.post(self.target,'close',**self.share).status_code,404)
        self.assertEqual(self.post(self.target,'poll',state='paused',**resumed).json,{})
        self.assertEqual(len(self.post(self.phone,'list').json['outputs']),1)
        with patch.object(remote.time,'monotonic',return_value=remote.time.monotonic()+21):
            self.assertEqual(self.post(self.target,'resume',state='paused',**resumed).status_code,404)

    def test_handoff(self):
        src=self.post(self.target,'arrive').json
        dest=self.post(self.phone,'arrive').json
        def pulse(client,device,**extra):
            return self.post(client,'presence',name='Mac',**device,**extra)
        run=dict(version='c'*32,position=12000,index=0,files=['d'*32])
        self.assertEqual(pulse(self.target,src,**dict(run,files=['/etc/passwd'])).status_code,400)
        self.assertEqual(pulse(self.target,src,**run).status_code,200)
        self.assertEqual(pulse(self.phone,src).status_code,404)
        other=self.create()
        fixtures.login(other)
        foreign=self.post(other,'arrive').json
        self.assertEqual(pulse(other,foreign).json['peers'],[])
        request=dict(peer=src['id'],version=run['version'])
        self.assertEqual(self.post(other,'take',**foreign,**request).status_code,404)
        self.assertEqual(self.post(self.target,'offer',**src,peer=dest['id'],version=run['version']).status_code,200)
        peers=pulse(self.phone,dest).json['peers']
        self.assertTrue(peers[0]['invited'])
        self.assertNotIn('files',peers[0])
        claim=self.post(self.phone,'take',**dest,**request).json
        self.assertEqual(claim['files'],run['files'])
        self.assertEqual(self.post(self.phone,'take',**dest,**request).status_code,409)
        self.assertFalse(pulse(self.target,src,**run).json['stop'])
        self.assertEqual(self.post(self.phone,'started',**dest,**request,token='wrong').status_code,409)
        self.assertEqual(self.post(self.phone,'started',**dest,**request,token=claim['token']).status_code,200)
        self.assertEqual(self.post(self.phone,'started',**dest,**request,token=claim['token']).status_code,200)
        self.assertTrue(pulse(self.target,src,**run).json['stop'])
        self.assertFalse(pulse(self.target,src,**dict(run,version='e'*32)).json['stop'])
        fixtures.post(self.target,'/auth/logout')
        self.assertEqual(pulse(self.phone,dest).json['peers'],[])

    def test_shared_queue(self):
        src=self.post(self.target,'arrive').json
        dest=self.post(self.phone,'arrive').json
        def pulse(client,device,**extra):
            return self.post(client,'presence',name='Mac',shared=True,**device,**extra).json['room']
        run=dict(version='c'*32,position=12000,index=0,files=['d'*32])
        local=pulse(self.target,src,**run)
        mirror=pulse(self.phone,dest)
        self.assertTrue(local['local'])
        self.assertFalse(mirror['local'])
        other=self.create()
        fixtures.login(other)
        self.assertFalse(pulse(other,self.post(other,'arrive').json)['active'])
        def command(revision):
            return self.post(self.phone,'sessionCommand',**dest,shared=True,revision=revision,verb='toggle')
        self.assertEqual(command('obsolete').status_code,409)
        self.assertEqual(command(mirror['revision']).status_code,200)
        self.assertEqual(len(pulse(self.target,src,**run)['commands']),1)
        self.assertFalse(pulse(self.target,src,**run)['commands'])
        self.assertEqual(command(mirror['revision']).status_code,200)
        with patch.object(remote.time,'monotonic',return_value=remote.time.monotonic()+9):
            self.assertFalse(pulse(self.target,src,**run)['commands'])
        remote.shared._rooms.clear()
        restored=pulse(self.phone,dest)
        self.assertTrue(restored['active'])
        self.assertFalse(restored['playing'])
        self.assertIsNone(restored['owner'])
        self.assertEqual(restored['position'],12000)

        other_view=pulse(self.target,src)
        self.assertEqual(other_view['revision'],restored['revision'])
        # Only the first reader of the abandoned revision can adopt it.
        self.assertFalse(pulse(self.phone,dest,restore='stale',**run)['local'])
        adopted=pulse(self.phone,dest,restore=restored['revision'],**run)
        self.assertTrue(adopted['local'])
        self.assertFalse(adopted['playing'])
        self.assertEqual(adopted['position'],12000)
        rival=pulse(self.target,src,restore=other_view['revision'],**run)
        self.assertFalse(rival['local'])
        self.assertEqual(rival['owner'],dest['id'])

    def test_ha_only_uses_explicit_browser_output(self):
        import ha_player
        src=self.post(self.target,'arrive').json
        uid=remote._devices[src['id']]['uid']
        def pulse(**options):
            return self.post(self.target,'presence',**src,name='PC',shared=True,boundOutput=True,
                             version='e'*32,index=0,position=0,files=['d'*32],**options).json['room']
        with self.target.application.app_context():
            pulse()
            self.assertIsNone(ha_player._room(uid))
            pulse(webId=self.key,webLease='wrong')
            self.assertIsNone(ha_player._room(uid))
            proof=dict(webId=self.key,webLease=self.share['lease'])
            pulse(**proof)
            room=ha_player._room(uid)
            self.assertEqual(room['web_id'],self.key)
            ha_player._room_command(uid,room,'next')
            self.assertEqual(pulse(**proof)['commands'][0]['webId'],self.key)
            pulse(outputId='hdmi',output='TV')
            ha_player._room_command(uid,ha_player._room(uid),'playlist',['d'*32])
            self.assertEqual(pulse(outputId='hdmi',output='TV')['commands'][0]['castId'],'hdmi')
            pulse()
            self.assertIsNone(ha_player._room(uid))

    def test_hidden_cast_controller(self):
        src=self.post(self.target,'arrive').json
        run=dict(name='Mac',shared=True,output='Salon',version='c'*32,
                 position=143000,index=0,files=['d'*32])
        initial=self.post(self.target,'presence',**src,**run).json['room']
        now=remote.time.monotonic()
        with patch.object(remote.time,'monotonic',return_value=now+65):
            watcher=self.post(self.phone,'arrive').json
            mirror=self.post(self.phone,'presence',name='Phone',shared=True,**watcher).json['room']
            self.assertEqual(mirror['owner'],src['id'])
            self.assertEqual(mirror['revision'],initial['revision'])
            self.assertEqual(self.post(self.phone,'presence',**src,**run).status_code,404)
            self.assertTrue(self.post(self.target,'presence',**src,**run).json['room']['local'])
        with patch.object(remote.time,'monotonic',return_value=now+160):
            self.assertEqual(self.post(self.target,'presence',**src,**run).status_code,404)
            watcher=self.post(self.phone,'arrive').json
            self.assertIsNone(self.post(self.phone,'presence',name='Phone',shared=True,**watcher).json['room']['owner'])

    def test_delivery(self):
        receipt = self.post(self.phone,'command',id=self.key,verb='play').json
        self.assertEqual(self.post(self.phone,'command',id=self.key,verb='play').status_code,409)
        def result():
            return self.post(self.phone,'result',id=self.key,**receipt).json['result']
        self.assertEqual(result(),'pending')
        for expected in ('play',None):
            reply = self.post(self.target,'poll',state='paused',**self.share)
            self.assertEqual(reply.json.get('verb'),expected)
        for status in (200,409):
            self.assertEqual(self.post(self.target,'ack',state='paused',result='gesture',
                                       **self.share,**receipt).status_code,status)
        self.assertEqual(result(),'gesture')

    def test_timeout(self):
        receipt = self.post(self.phone,'command',id=self.key,verb='next').json
        now = remote.time.monotonic()
        with patch.object(remote.time,'monotonic',return_value=now+9):
            self.assertEqual(self.post(self.phone,'result',id=self.key,**receipt).json['result'],'expired')
            self.assertEqual(self.post(self.target,'poll',state='paused',**self.share).json,{})
        with patch.object(remote.time,'monotonic',return_value=now+31):
            self.assertFalse(self.post(self.phone,'list').json['outputs'])
            self.assertEqual(self.post(self.target,'poll',state='paused',**self.share).status_code,404)

    def test_logout(self):
        self.post(self.phone,'command',id=self.key,verb='play')
        fixtures.post(self.phone,'/auth/logout')
        self.assertEqual(self.post(self.target,'poll',state='paused',**self.share).json,{})
        fixtures.post(self.target,'/auth/logout')
        self.assertFalse(self.post(self.member(),'list').json['outputs'])


if __name__ == '__main__':
    unittest.main()
