"""Two synthetic accounts, one shared browser. No real identity provider or network."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

from flask import Flask
import community
import discovery
import jelly_config
import library_ui
import personal
import personal_access
import pipeline
import playlist_mix
import playlist_session as session
import playlist_sync as sync
import playlist_ui as ui


INITIAL = dict(id='local-admin',username='alex',role='admin',provider='local')
OTHER = dict(id='oidc-2',username='alex',role='user',provider='oidc')
UID = 'a'*32
BASE = '/api/playlists'
TRACK = dict(fileId='track',recordingId=None,title='Fiction',artist='Studio',durationMs=120000,
             playable=True,energy=60,genres=['pop'],traits=set())


class Isolation(unittest.TestCase):
    def use(self, change):
        self.addCleanup(change.stop)
        return change.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.user = OTHER
        self.use(patch.dict(sys.modules,accounts=SimpleNamespace(current_user=lambda:self.user)))
        self.use(patch.object(pipeline,'STATE',self.root))
        self.use(patch.dict(community.cache,{},clear=True))
        self.use(patch.object(library_ui,'albums',{}))
        self.use(patch.dict(library_ui.data,files={'track':dict(stamp=[1])}))
        self.use(patch.object(ui.source,'inventory',side_effect=lambda **kw:[dict(TRACK)]))
        self.cfg = dict(key='management',url='https://fake.invalid',users={UID:'Personnel','b'*32:'Autre'})
        self.use(patch.object(jelly_config,'connection',return_value=self.cfg))
        self.use(patch.dict(session._sessions,{},clear=True))
        self.use(patch.dict(sync.plans,{},clear=True))
        self.app = Flask(__name__)
        self.app.testing = True
        for bp in (discovery.bp,ui.bp,session.bp,sync.bp):
            self.app.register_blueprint(bp)
        self.app.config['PLAYLIST_OWNER_SESSION'] = session.owner_session
        self.client = self.app.test_client()
        community.init()
        community.store('chart:2026-01',[dict(artist='Artist',title='Album',rank=1)])

    def test_discovery_migration_and_restart(self):
        mark = self.client.get('/discover/list?week=2026-01').json[0]['mark']
        community.store_many({'mark:'+mark:'favorite','level':87,'user:'+UID+':listening':dict(total=78)})
        community.init()
        self.assertFalse(self.client.get('/discover/home').json['shelves']['saved'])
        self.assertEqual(self.client.get('/discover/home?profile='+UID).status_code,404)
        self.assertEqual(self.client.post('/discover/sync?profile='+UID,json={}).status_code,404)
        self.client.post('/discover',json=dict(action='level',value=5))
        self.client.post('/discover',json=dict(action='mark',key=mark,value='later'))
        self.user = INITIAL
        home = self.client.get('/discover/home').json
        self.assertEqual(home['level'],87)
        self.assertEqual(home['shelves']['saved'][0]['pref'],'favorite')
        with self.app.test_request_context():
            self.assertEqual(personal.stats(UID)['total'],78)
        community.init()
        self.user = dict(OTHER,role='admin',username='renamed')
        home = self.client.get('/discover/home').json
        self.assertEqual(home['level'],5)
        self.assertEqual(home['shelves']['saved'][0]['pref'],'later')
        with self.app.test_request_context():
            self.assertEqual(personal.stats(UID),{})

    def test_browser_migration(self):
        folder = self.root/'playlists'
        folder.mkdir()
        options = dict(profileIds=['local'],name=ui.engine.MIX,count=1)
        result = dict(options,tracks=[{k:TRACK[k] for k in ('fileId','recordingId','artist','title','durationMs')}],
                      draftId='c'*32,revision=99,warnings=[])
        ref = dict(draftId=result['draftId'],revision=99)
        with sqlite3.connect(folder/'private.sqlite') as db:
            db.execute('CREATE TABLE drafts(actor,id,rev,saved,created,body,PRIMARY KEY(actor,id,saved))')
            db.execute('INSERT INTO drafts VALUES (?,?,99,1,1,?)',('old',ref['draftId'],json.dumps([options,result])))
            db.execute('CREATE TABLE weekly(actor,id,weekday,discovery,last_day,PRIMARY KEY(actor,id))')
            db.execute('INSERT INTO weekly VALUES (?,?,3,50,1)',('old',ref['draftId']))
            db.execute('CREATE TABLE notes(actor,id,stamp,body,PRIMARY KEY(actor,id))')
            stamp = hashlib.sha256(b'[1]').hexdigest()
            for old,label in [('one','classic'),('two','family')]:
                db.execute('INSERT INTO notes VALUES (?,?,?,?)',(old,'track',stamp,json.dumps([label])))
        db.close()
        def notes():
            return self.client.post(BASE+'/notes',json={'query':'Fiction'}).json['tracks'][0]['notes']
        self.assertEqual(self.client.get(BASE).json['drafts'],[])
        self.assertIsNone(notes())
        for action in ('save','renew','label','weekly'):
            self.assertEqual(self.client.post(BASE+'/'+action,json=ref).status_code,409)
        mine = self.client.post(BASE+'/preview',json=dict(options,title='Privé')).json
        self.assertEqual(self.client.post(BASE+'/save',json=mine).status_code,200)
        self.user = INITIAL
        home = self.client.get(BASE).json
        self.assertEqual([d['draftId'] for d in home['drafts']],[ref['draftId']])
        self.assertIn(ref['draftId'],home['weekly'])
        self.assertEqual(notes(),['family'])
        self.assertEqual(self.client.post(BASE+'/save',json=mine).status_code,409)
        self.user = OTHER
        self.assertEqual(self.app.test_client().get(BASE).json['drafts'],[mine])
        with self.app.test_request_context():
            scope = ui.access()
        self.assertTrue(playlist_mix.inventory(self.app,scope,['local']))

    def test_session_and_listening(self):
        self.user = INITIAL
        fake = dict(actor=UID,deviceId='demo',token='personal-token',name='Personnel',privateVerified=False,
                    serverId='one',version='test',url=self.cfg['url'])
        self.use(patch.object(session,'_server',return_value=(self.cfg,{k:fake[k] for k in ('url','serverId','version')})))
        self.use(patch.object(session,'_enabled'))
        verify = self.use(patch.object(session,'_verify'))
        self.use(patch.object(session,'_revoke',return_value=True))
        with self.app.test_request_context():
            key,entry = session._store(fake,300)
        self.addCleanup(session._drop,key)
        self.client.set_cookie(session.COOKIE,key,secure=True)
        host = 'https://localhost'
        def home():
            return self.client.get('/discover/home',base_url=host).json
        self.assertEqual(set(home()['profiles']),{'local',UID})
        reply = Mock(status_code=200)
        reply.json.side_effect = [dict(Items=[dict(Id='i',AlbumArtist='Artist',Name='Secret',
            UserData=dict(PlayCount=3,IsFavorite=True))],TotalRecordCount=1),
            dict(Items=[],TotalRecordCount=0),dict(Items=[],TotalRecordCount=0)]
        with patch.object(personal.requests.Session,'get',return_value=reply) as remote:
            self.assertEqual(self.client.post('/discover/sync?profile='+UID,base_url=host,json={}).status_code,204)
            self.assertIn('personal-token',remote.call_args.kwargs['headers']['Authorization'])
            self.assertNotIn('management',str(remote.call_args))
            self.assertIn('DeviceId="demo"',remote.call_args.kwargs['headers']['Authorization'])
        self.user = dict(OTHER,role='admin')
        verify.reset_mock()
        self.assertEqual(set(home()['profiles']),{'local'})
        self.assertEqual(self.client.get('/discover/home?profile='+UID,base_url=host).status_code,404)
        self.assertFalse(self.client.get(BASE+'/session',base_url=host).json['connected'])
        self.client.post(BASE+'/session/logout',base_url=host)
        verify.assert_not_called()
        self.assertIn(key,session._sessions)
        # Even the same verified Jellyfin identity has separate local snapshots.
        with self.app.test_request_context():
            second,_ = session._store(dict(fake,token='other-token'),300)
        self.addCleanup(session._drop,second)
        self.client.set_cookie(session.COOKIE,second,secure=True)
        self.assertEqual(self.client.get('/discover/home?profile='+UID,base_url=host).json['stats'],{})
        self.client.post(BASE+'/session/logout',base_url=host)
        self.user = INITIAL
        self.client.set_cookie(session.COOKIE,key,secure=True)
        data = self.client.get('/discover/home?profile='+UID,base_url=host).json
        self.assertEqual(data['stats']['favorites'][0]['title'],'Secret')
        self.client.post(BASE+'/session/logout',base_url=host)
        self.assertNotIn(key,session._sessions)

    def test_pending_logout_lan(self):
        self.use(patch.object(session.preferences,'local_allowed',return_value=True))
        self.use(patch.object(session.preferences,'local_origin',return_value='http://localhost'))
        self.use(patch.object(session,'_server',return_value=(self.cfg,dict(url=self.cfg['url']))))
        self.use(patch.object(session,'_enabled'))
        self.use(patch.object(session,'_call',return_value=dict(Code='654321',Secret='demo')))
        exchange = self.use(patch.object(session,'_exchange'))

        @self.app.post('/auth/logout')
        def logout():
            return dict(done=session.disconnect_current())

        self.assertEqual(self.client.post(BASE+'/session/start').json['code'],'654321')
        key, = session._sessions
        self.addCleanup(session._drop,key)
        self.user = INITIAL
        state = self.client.post(BASE+'/session/check').json
        self.assertFalse(state['pending'])
        self.assertNotIn('code',state)
        exchange.assert_not_called()
        self.client.post('/auth/logout')
        self.assertIn(key,session._sessions)
        self.user = OTHER
        self.assertTrue(self.client.post('/auth/logout').json['done'])
        self.assertNotIn(key,session._sessions)

    def test_sync_and_anonymous(self):
        (self.root/'playlist-sync.json').write_text(json.dumps(dict(grants={'legacy':1})))
        with self.app.test_request_context():
            self.assertFalse(sync.load()['grants'])
            sync.save(dict(grants={'other':1}))
            token = sync.review(dict(plan=dict(action='create',reviewRequired=True,proposed=dict(ids=[])),canRestore=False),{})['simulationId']
        self.user = INITIAL
        with self.app.test_request_context():
            self.assertEqual(sync.load()['grants'],{'legacy':1})
            with self.assertRaisesRegex(sync.Blocked,'expired'):
                sync.commit({},None,dict(confirm=True,simulationId=token))
        self.user = None
        for url in (BASE,BASE+'/session','/discover/home'):
            self.assertEqual(self.client.get(url).status_code,401)
        with self.assertRaises(PermissionError):
            personal_access.account()


if __name__=='__main__':
    unittest.main()
