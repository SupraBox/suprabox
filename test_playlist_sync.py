"""Private Jellyfin contract tests. Every HTTP method terminates in FakeServer."""
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask
import requests
import playlist_sync as sync
import playlist_dynamic as dynamic
from test_jellyfin_playlists import Reader, owner, a, b, song, other, playlist, rec


class FakeServer(Reader):
    def __init__(self):
        super().__init__()
        self.actor = owner
        self.writes = []
        self.lost = False
        self.shared = False

    def request(self, method, url, **kw):
        base=getattr(self,'base','https://fake.invalid')
        assert url.startswith(base+'/')
        assert kw['allow_redirects'] is False
        assert 'private-token' in kw['headers']['Authorization']
        path = url.removeprefix(base)
        if path=='/System/Info/Public':
            value = dict(Id='test-server',Version='test')
        elif path=='/Users/Me':
            value = dict(Id=self.actor)
        elif method=='GET':
            value = self(path, **kw['params'])
        else:
            assert method=='POST' and path in ('/Playlists','/Playlists/'+playlist)
            body = kw['json']
            assert body['IsPublic'] is False and body['Users']==[]
            assert set(body) <= {'Name','Ids','UserId','MediaType','IsPublic','Users'}
            if path=='/Playlists':
                assert body['UserId']==owner and body['MediaType']=='Audio'
            self.writes.append(body)
            self.rows['Playlist'] = [dict(Type='Playlist',Id=playlist,Name=body['Name'])]
            self.meta.update(ItemIds=body['Ids'],OpenAccess=self.shared)
            self.entries = [dict(Id=x, PlaylistItemId=str(i)) for i,x in enumerate(body['Ids'])]
            if self.lost:
                raise requests.Timeout('private-token')
            value = {'Id':playlist}
        return SimpleNamespace(status_code=200,content=True,json=lambda:deepcopy(value))


class Sync(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.server = FakeServer()
        self.app = Flask(__name__)
        self.app.register_blueprint(sync.bp)
        self.app.register_blueprint(sync.jelly_config.bp)
        self.client = self.app.test_client()
        self.session = dict(url='https://fake.invalid',token='private-token',privateVerified=True,
                            serverId='test-server',version='test')
        self.app.config['PLAYLIST_OWNER_SESSION'] = lambda:self.session
        self.spec = dict(owner=owner,draftId='demo',revision=1)
        self.draft = dict(name='Mix',profileIds=[a],warnings=['private warning'],
            tracks=[dict(fileId=x,recordingId=rec if x=='a' else None,title='Test',
                         artist='Example',durationMs=10000,reasons=['private reason']) for x in 'aba'])
        files = {x:dict(root='library', rel=x, seconds=10, disc=1, n=1) for x in 'ab'}
        cfg = dict(url=self.session['url'],users={owner:'Owner',a:'A',b:'B'},key='server-key')
        for change in (patch('personal_access.account',return_value='account-a'),
                       patch.object(sync.m,'STATE',Path(self.tmp.name)),
                       patch.object(sync.library_ui,'data',dict(files=files)),
                       patch.object(sync.jelly_config,'connection',return_value=cfg),
                       patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'),
                       patch.dict(sys.modules,playlist_ui=SimpleNamespace(load_draft=lambda *args:self.draft)),
                       patch.object(requests.Session,'request',side_effect=self.server.request)):
            change.start()
            self.addCleanup(change.stop)
        sync.plans.clear()
        self.grant()

    def post(self, action, code=200, **args):
        r = self.client.post('/api/playlists/jellyfin/'+action,json={**self.spec,**args})
        self.assertEqual(r.status_code,code,r.data)
        self.assertNotIn(b'private-',r.data)
        return r.json

    def grant(self, grant=True):
        self.server.actor = a
        self.post('consent',confirm=True,grant=grant)
        self.server.actor = owner

    def create(self):
        plan = self.post('preview')
        self.assertEqual(plan['action'],'create',plan)
        self.assertEqual(plan['exclusions'],[2])
        self.assertEqual([x['destination'] for x in plan['differences']],[1,2])
        self.assertFalse(self.server.writes)
        self.post('apply',simulationId=plan['simulationId'],confirm=True)
        self.assertEqual(self.server.meta['ItemIds'],[song,other])

    def change(self):
        self.spec['revision'] += 1
        self.draft['tracks'] = self.draft['tracks'][1:2]
        self.grant()
        return self.post('preview')['simulationId']

    def test_private_manual_renewal(self):
        self.draft['profileIds'] = [owner]
        self.draft['tracks'] = self.draft['tracks'][:2]
        self.post('renew-linked',409,confirm=True,linked='missing')
        self.assertFalse(self.server.writes)
        plan = self.post('preview',personalOnce=True)
        token = self.post('apply',simulationId=plan['simulationId'],confirm=True)['linked']
        self.spec['revision'] += 1
        self.draft['tracks'].reverse()
        self.post('renew-linked',409,confirm=False,linked=token)
        self.server.meta['OpenAccess'] = True
        self.post('renew-linked',409,confirm=True,linked=token)
        self.server.meta['OpenAccess'] = False
        self.server.rows['Playlist'][0]['Name'] = 'External'
        self.post('renew-linked',409,confirm=True,linked=token)
        self.server.rows['Playlist'][0]['Name'] = 'Mix'
        self.assertEqual(len(self.server.writes),1)
        result = self.post('renew-linked',confirm=True,linked=token)
        self.assertTrue(result['verified'] and result['canRestore'])
        self.assertEqual(self.server.meta['ItemIds'],[other,song])
        self.post('renew-linked',409,confirm=True,linked=token)
        self.assertEqual(self.post('renew-linked',confirm=True,linked=result['linked'])['action'],'unchanged')
        self.assertEqual(len(self.server.writes),2)
        self.assertFalse(sync.load()['schedules'])

    def test_personal_once(self):
        for profile in ('local',owner):
            self.draft['profileIds'] = [profile]
            plan = self.post('preview',personalOnce=True)
            self.assertEqual(plan['action'],'create')
            self.assertFalse(self.server.writes)
        before = sync.load()['grants']
        self.post('apply',409,simulationId=plan['simulationId'],confirm=False)
        self.post('apply',simulationId=plan['simulationId'],confirm=True)
        self.post('apply',409,simulationId=plan['simulationId'],confirm=True)
        self.assertEqual(sync.load()['grants'],before)
        self.assertEqual(self.post('preview')['blockers'],['consent-required'])
        self.assertEqual(self.post('preview',personalOnce=True)['action'],'unchanged')
        self.assertEqual(len(self.server.writes),1)
        self.assertFalse(self.server.writes[0]['IsPublic'])
        self.assertEqual(self.server.writes[0]['Users'],[])
        for field,value in [('IsPublic',True),('Users',[a]),('OwnerUserId',b)]:
            with patch.dict(self.server.meta,{field:value}):
                self.assertFalse(self.post('preview',personalOnce=True)['canApply'])

    def test_once_cannot_authorize_others_or_changed_tracks(self):
        for profiles in ([a],[owner,a],['local',b]):
            self.draft['profileIds'] = profiles
            self.assertEqual(self.post('preview',personalOnce=True)['blockers'],['consent-required'])
        self.draft['profileIds'] = ['local']
        token = self.post('preview',personalOnce=True)['simulationId']
        self.draft['tracks'].pop()
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertFalse(self.server.writes)

    def test_rotation_personal_create(self):
        self.draft.update(profileIds=[owner],tracks=[dict(self.draft['tracks'][1],fileId=str(i)) for i in range(20)])
        self.server.rows['Audio']=[dict(self.server.rows['Audio'][1],Id=format(i+100,'032x'),Path='/music/'+str(i)) for i in range(20)]
        files=sync.library_ui.data['files']
        files.update({str(i):dict(files['b'],rel=str(i)) for i in range(20)})
        args=dict(remote=True,confirm=True,rate=30,recent=0,count=20,days=1)
        with self.app.test_request_context():
            def create():
                return dynamic.configure(args,'demo',1,self.draft,'account-a')
            with self.assertRaises(sync.Blocked): create()
            args['createPrivate']=True
            self.session['privateVerified']=False
            with self.assertRaises(sync.Blocked): create()
            self.session['privateVerified']=True
            args['owner']=b
            with self.assertRaises(sync.Blocked): create()
            args['owner']=owner
            self.assertFalse(self.server.writes)
            self.assertEqual(create()['target'],playlist)
            self.assertEqual(create()['target'],playlist)
            self.assertEqual(len(self.server.writes),1)
            self.assertEqual(len(self.server.writes[0]['Ids']),20)

    def test_rotation_lost_reply(self):
        self.draft.update(profileIds=['local'],tracks=self.draft['tracks'][:2])
        self.server.lost=True
        with self.app.test_request_context():
            for _ in range(2):
                with self.assertRaises(sync.Blocked):
                    dynamic.configure(dict(remote=True,confirm=True,createPrivate=True,rate=30,recent=0,count=2,days=1),
                                      'demo',1,self.draft,'account-a')
        self.assertEqual(len(self.server.writes),1)

    def test_admin_private_proof(self):
        self.server.rows['Playlist']=[dict(Type='Playlist',Id=playlist,Name='Test')]
        def post(action,**extra):
            return self.client.post('/admin/jellyfin',json=dict(action='private-'+action,name='Test',**extra))
        with patch.object(sync.jelly_config,'persist') as save:
            proof=post('check').get_json()['proof']
            self.assertEqual(post('enable',proof=proof).status_code,409)
            self.assertEqual(post('enable',proof='expired',confirm=True).status_code,409)
            self.server.meta['OpenAccess']=True
            self.assertEqual(post('enable',proof=proof,confirm=True).status_code,409)
            save.assert_not_called()
            self.server.meta['OpenAccess']=False
            self.assertEqual(post('enable',proof=proof,confirm=True).status_code,200)
            self.assertEqual(save.call_args.args[0]['privateServer'],'test-server@test')
            self.assertEqual(post('disable').status_code,200)
            self.assertEqual(save.call_args.args[0]['privateServer'],'')
            self.assertFalse(self.server.writes)

    def test_background_device_after_restart(self):
        import accounts, jelly_link, playlist_session as ps
        self.draft['profileIds']=['local']
        self.post('consent',confirm=True,grant=True,profileId='local')
        self.create()
        self.session.update(actor=owner,deviceId='demo')
        accounts.init('test-only-password-long')
        cfg=sync.jelly_config.connection()
        server={k:self.session[k] for k in ('url','serverId','version')}
        with self.app.app_context(), patch('personal_access._key',return_value='account-a'), \
                patch.object(accounts,'_user',return_value={'id':'local-admin'}), \
                patch.object(ps,'_server',return_value=(cfg,server)), \
                patch.object(ps,'_call',return_value={'Id':owner}), \
                patch.dict('os.environ',JELLYFIN_PLAYLIST_PRIVATE_VERIFIED='test-server@test'):
            jelly_link.save('account-a',self.session)
            args=dict(days=1,rate=30,count=2,recent=0,remote=True,confirm=True)
            legacy=dynamic.configure(args,'demo',1,self.draft,'account-a')
            job=dynamic.configure(dict(args,untilUnlinked=True),'demo',1,self.draft,'account-a')
            self.assertIsNone(job['expires'])
            self.assertTrue(legacy['expires'])
            accounts.init()
            new=dict(self.draft,tracks=self.draft['tracks'][1:2],revision=2)
            legacy['expires']=1
            with self.assertRaises(sync.Blocked):
                dynamic.publish('account-a','demo',new,legacy)
            self.assertIn('Synchronisée',dynamic.publish('account-a','demo',new,job))
            self.assertEqual(self.server.meta['ItemIds'],[other])
            jelly_link.remove(jelly_link.load('account-a'))
            self.assertIn('Quick Connect',dynamic.publish('account-a','demo',new,job))
            jelly_link.save('account-a',dict(self.session,deviceId='other'))
            with self.assertRaises(sync.Blocked):
                dynamic.publish('account-a','demo',new,job)
            self.assertEqual(len(self.server.writes),2)

    def test_persistent_scheduled_review(self):
        import accounts, jelly_link, personal_access, playlist_session as ps
        actor=personal_access.INITIAL
        self.draft.update(profileIds=['local'])
        self.session.update(actor=owner,deviceId='demo')
        accounts.init('test-only-password-long')
        cfg=sync.jelly_config.connection()
        server={k:self.session[k] for k in ('url','serverId','version')}
        with patch('personal_access.account',return_value=actor), \
                patch.object(accounts,'_user',return_value={'id':'local-admin'}), \
                patch.object(ps,'_server',return_value=(cfg,server)), \
                patch.object(ps,'_call',return_value={'Id':owner}), \
                patch.dict('os.environ',JELLYFIN_PLAYLIST_PRIVATE_VERIFIED='test-server@test'):
            jelly_link.save(actor,self.session)
            self.post('consent',confirm=True,grant=True,profileId='local')
            self.post('schedule',confirm=True,intervalHours=6)
            accounts.init()
            with patch.object(sync.time,'time',return_value=sync.time.time()+22000):
                dynamic.review_saved(self.app)
                job=next(iter(sync.load(actor)['schedules'].values()))
                self.assertEqual(job['last']['action'],'create')
                self.assertFalse(self.server.writes)
                self.assertFalse(sync.load('different-account')['schedules'])

    def test_worker_outage_restart_and_lost_reply(self):
        import json
        import accounts, jelly_link, personal_access, playlist_session as ps
        from flask import g
        actor=personal_access.INITIAL
        self.draft.update(profileIds=['local'],name=dynamic.ui.engine.MIX)
        self.session.update(actor=owner,deviceId='demo')
        accounts.init('test-only-password-long')
        cfg=sync.jelly_config.connection()
        server={k:self.session[k] for k in ('url','serverId','version')}
        tracks=[dict(t,playable=True,traits=set()) for t in self.draft['tracks'][:2]]
        with self.app.app_context(), patch('personal_access.account',return_value=actor), \
                patch.object(accounts,'_user',return_value={'id':'local-admin'}), \
                patch.object(ps,'_server',return_value=(cfg,server)) as probe, \
                patch.object(ps,'_call',return_value={'Id':owner}), \
                patch.object(dynamic.ui,'local_inventory',return_value=tracks), \
                patch.dict('os.environ',JELLYFIN_PLAYLIST_PRIVATE_VERIFIED='test-server@test'):
            self.post('consent',confirm=True,grant=True,profileId='local')
            self.create()
            jelly_link.save(actor,self.session)
            args=dict(days=1,rate=100,count=1,recent=0,remote=True,confirm=True,untilUnlinked=True)
            job=dynamic.configure(args,'demo',1,self.draft,actor)
            job['next']=0
            g.playlist_scope=dict(accountKey=actor,profileIds=['local'])
            options=dict(profileIds=['local'],name=self.draft['name'],pinned=['b'])
            with dynamic.ui.database() as (db,_):
                db.execute("INSERT INTO drafts VALUES (?, 'demo',1,1,1,?)",
                           (actor,json.dumps([options,self.draft])))
                db.execute("INSERT INTO rotations VALUES ('broken','demo','{')")
                dynamic.write_job(db,actor,'demo',job)
            accounts.init()
            probe.side_effect=OSError('offline')
            dynamic.tick(self.app)
            _,rev,_,waiting=dynamic.read('demo')
            self.assertNotEqual(rev,1)
            self.assertTrue(waiting['waiting'])
            self.assertEqual(len(self.server.writes),1)
            probe.side_effect=None
            self.server.lost=True
            with patch.object(dynamic.time,'time',return_value=waiting['retryAt']+1):
                dynamic.tick(self.app)
            _,same,_,retry=dynamic.read('demo')
            self.assertEqual(same,rev)
            self.assertTrue(retry['waiting'])
            self.assertEqual(self.server.meta['ItemIds'],[other])
            self.server.lost=False
            accounts.init()
            with patch.object(dynamic.time,'time',return_value=retry['retryAt']+1):
                dynamic.tick(self.app)
                dynamic.tick(self.app)
            _,same,_,done=dynamic.read('demo')
            self.assertEqual(same,rev)
            self.assertFalse(done['waiting'])
            self.assertIn('Synchronisée',done['status'])
            self.assertEqual(len(self.server.writes),2)
            self.assertNotIn('private-token',str(done))
            self.assertFalse(sync.load('different-account')['links'])

    def test_dynamic_keeps_target(self):
        self.draft['profileIds']=['local']
        self.post('consent',confirm=True,grant=True,profileId='local')
        self.create()
        self.session.update(actor=owner)
        with self.app.app_context(), patch.object(dynamic.playlist_session,'scheduled_owner') as session, \
                patch.object(dynamic.playlist_session,'still_active',return_value=True), \
                patch.object(dynamic,'enabled',return_value=True):
            job=dynamic.configure(dict(days=1,rate=30,count=2,recent=0,remote=True,confirm=True),
                                  'demo',1,self.draft,'account-a')
            new=dict(self.draft,tracks=self.draft['tracks'][1:2],revision=2)
            session.return_value=None
            self.assertIn('Quick Connect',dynamic.publish('account-a','demo',new,job))
            self.assertEqual(len(self.server.writes),1)
            session.return_value=self.session
            with patch.object(dynamic.playlist_session,'still_active',side_effect=[True,False]):
                with self.assertRaisesRegex(sync.Blocked,'expired'):
                    dynamic.publish('account-a','demo',new,job)
            self.assertEqual(len(self.server.writes),1)
            self.assertNotIn('pending',sync.load('account-a')['links'][job['link']])
            self.assertIn('Synchronisée',dynamic.publish('account-a','demo',new,job))
            self.assertEqual(self.server.meta['ItemIds'],[other])
            self.assertNotIn('UserId',self.server.writes[-1])
            self.assertEqual(job['target'],playlist)
            self.server.meta['ItemIds']=[song]
            with self.assertRaises(sync.Blocked):
                dynamic.publish('account-a','demo',new,job)
            self.assertEqual(len(self.server.writes),2)
            self.server.meta['ItemIds']=[other]
            self.post('consent',confirm=True,grant=False,profileId='local')
            with self.assertRaisesRegex(sync.Blocked,'revoked'):
                dynamic.publish('account-a','demo',new,job)
            self.assertEqual(len(self.server.writes),2)

    def test_custom_title(self):
        self.draft.update(title='Trajet été',description='private-description')
        self.assertEqual(self.post('preview')['blockers'],['consent-required'])
        self.grant()
        self.assertEqual(self.post('preview')['name'],'Trajet été')
        self.create()
        self.assertEqual(self.server.rows['Playlist'][0]['Name'],'Trajet été')
        self.assertEqual(self.draft['name'],'Mix')

    def test_roundtrip(self):
        self.create()
        self.assertEqual(self.post('preview')['action'],'unchanged')
        token = self.change()
        self.post('apply',simulationId=token,confirm=True)
        self.assertEqual(self.server.meta['ItemIds'],[other])
        restore = self.post('restore')
        self.assertEqual(restore['action'],'restore')
        self.post('apply',simulationId=restore['simulationId'],confirm=True)
        self.assertEqual(self.server.meta['ItemIds'],[song,other])
        self.assertNotIn('private-token',sync.storage().read_text())

    def test_isolation(self):
        token = self.post('preview')['simulationId']
        self.post('apply',409,simulationId=token)
        self.server.actor = b
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertFalse(self.post('preview',owner=b)['canApply'])
        self.grant(False)
        self.post('apply',409,simulationId=token,confirm=True)
        self.session['privateVerified'] = False
        self.assertFalse(self.post('preview')['canApply'])
        self.assertFalse(self.server.writes)

    def test_lost_create(self):
        self.server.lost = True
        token = self.post('preview')['simulationId']
        self.post('apply',409,simulationId=token,confirm=True)
        sync.plans.clear()
        self.assertEqual(self.post('preview')['blockers'],['creation-uncertain'])
        self.post('apply',409,simulationId=token,confirm=True)
        recovery = self.post('recover')
        self.assertEqual(recovery['playlistId'],playlist)
        self.post('apply',simulationId=recovery['simulationId'],confirm=True)
        self.assertEqual(self.post('preview')['action'],'unchanged')
        self.assertEqual(len(self.server.writes),1)

    def test_lost_update(self):
        self.create()
        self.server.lost = True
        self.post('apply',409,simulationId=self.change(),confirm=True)
        sync.plans.clear()
        self.assertEqual(self.post('preview')['action'],'unchanged')
        self.assertEqual(len(self.server.writes),2)

    def test_manual(self):
        self.create()
        token = self.change()
        self.server.rows['Playlist'][0]['Name']='Manual'
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertEqual(self.post('preview')['blockers'],['manual-change'])
        self.assertEqual(len(self.server.writes),1)

    def test_schedule(self):
        self.assertEqual(self.post('preview')['intervalHours'],0)
        self.post('schedule',confirm=True,intervalHours=6)
        with patch.object(sync.time,'time',return_value=sync.time.time()+22000):
            sync.tick(lambda spec:self.app.test_request_context())
        self.assertEqual(next(iter(sync.load()['schedules'].values()))['last']['action'],'create')
        self.assertFalse(self.server.writes)
        self.post('schedule',confirm=True,intervalHours=0)
        self.assertEqual(sync.load()['schedules'],{})

    def test_shared(self):
        self.server.shared=True
        token = self.post('preview')['simulationId']
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertFalse(self.post('preview')['canApply'])
        self.assertEqual(len(self.server.writes),1)

    def test_docker_read_only(self):
        self.server.base='http://jellyfin:8096'
        cfg=sync.jelly_config.connection()
        cfg['url']=self.server.base
        self.session.update(url=cfg['url'],privateVerified=False,actor=owner)
        self.draft['profileIds']=[owner]
        self.assertTrue(self.post('preview')['readOnly'])
        self.assertFalse(self.server.writes)
        for url in ('http://jellyfin:8096.other','http://jellyfin:8096@other','http://other:8096'):
            with self.assertRaises(sync.Blocked):
                sync.Transport(dict(cfg,url=url),dict(self.session,url=url))

    def test_catalog_only(self):
        self.session.update(privateVerified=False, actor=owner, deviceId='desktop-test')
        self.draft['profileIds']=[owner]
        self.server.calls.clear()
        plan=self.post('preview')
        self.assertTrue(plan['readOnly'])
        self.assertNotIn('simulationId',plan)
        self.assertEqual(plan['matches'],['matched','matched','duplicate'])
        self.assertEqual(plan['exclusions'],[2])
        self.assertEqual(set(self.server.calls),{'/Items'})
        self.post('apply',409,confirm=True,simulationId='invalid')
        self.post('schedule',409,confirm=True,intervalHours=168)
        self.assertFalse(sync.plans)
        self.assertFalse(self.server.writes)
        self.draft['profileIds']=[a]
        self.assertEqual(self.post('preview')['blockers'],['consent-required'])
        self.server.actor=b
        self.assertTrue(self.post('preview')['localOnly'])

    def test_no_session(self):
        self.session = None
        self.server.calls.clear()
        result = self.post('preview')
        self.assertTrue(result['localOnly'])
        self.assertFalse(result['canApply'])
        self.assertFalse(self.server.calls)
        self.post('apply',409,simulationId=result['simulationId'],confirm=True)

    def test_stale_and_replay(self):
        token = self.post('preview')['simulationId']
        self.draft['name']='Changed'
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertFalse(self.server.writes)
        self.assertEqual(self.post('preview')['blockers'],['consent-required'])
        self.grant()
        token = self.post('preview')['simulationId']
        with patch.object(sync.time,'time',return_value=sync.time.time()+601):
            self.post('apply',409,simulationId=token,confirm=True)
        self.create()
        self.post('apply',409,simulationId=token,confirm=True)
        self.assertEqual(len(self.server.writes),1)

    def test_ambiguous(self):
        self.server.rows['Audio'].append(dict(self.server.rows['Audio'][0],Id=b))
        plan = self.post('preview')
        self.assertEqual(plan['ambiguities'],[0,2])
        self.assertFalse(plan['canApply'])
        self.post('apply',409,simulationId=plan['simulationId'],confirm=True)


if __name__=='__main__':
    unittest.main()
