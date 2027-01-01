"""Loopback integration tests for the playlist_ui and playlist_sync blueprints.

Run after both modules are available with python -m unittest test_playlist_transmission.

The fake server deliberately accepts duplicate creations. A lost response is a
real socket close after mutation. No server URL or credential is read from the
environment. Only the catalog, credentials and HTTPS routing are fixtures.
"""
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from urllib.parse import parse_qs, urlsplit

from flask import Flask
import requests
import playlist_ui
import playlist_sync as sync
import community


OWNER, OTHER, FIRST, SECOND, THIRD = [f'{n:032x}' for n in range(1,6)]


class FakeJellyfin(HTTPServer):
    def __init__(self):
        super().__init__(('127.0.0.1',0), Handler)
        self.sessions = {'session-a':OWNER, 'session-b':OTHER}
        self.audio = [dict(Id=key, Type='Audio', Path=f'/music/{name}.opus',
                           RunTimeTicks=1800000000) for name,key in zip('abc',[FIRST,SECOND,THIRD])]
        self.playlists = {}
        self.posts = []
        self.drop = False


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,status,data=None):
        self.send_response(status)
        self.send_header('Content-Type','application/json')
        self.end_headers()
        if data is not None:
            self.wfile.write(json.dumps(data).encode())

    def route(self):
        url = urlsplit(self.path)
        self.params = {k.lower():v[0] for k,v in parse_qs(url.query).items()}
        self.actor = self.server.sessions.get(self.headers.get('X-Emby-Token'))
        self.parts = url.path.strip('/').split('/')
        self.key = self.parts[1] if len(self.parts)>1 else None
        self.row = self.server.playlists.get(self.key)
        return (self.actor and self.params.get('userid',self.actor)==self.actor and
                (not self.key or (self.row and self.row['owner']==self.actor)))

    def do_GET(self):
        if self.path=='/System/Info/Public':
            return self.reply(200,dict(Id='fiction',Version='test'))
        if self.path=='/Users/Me':
            uid = self.server.sessions.get(self.headers.get('X-Emby-Token'))
            return self.reply(200 if uid else 401,dict(Id=uid))
        if not self.route():
            return self.reply(403)
        if self.parts==['Items']:
            kind = self.params['includeitemtypes']
            rows = dict(Audio=self.server.audio, MusicAlbum=[], Playlist=[
                dict(Id=k,Name=v['name'],Type='Playlist') for k,v in self.server.playlists.items()
                if v['owner']==self.actor])[kind]
        elif self.parts==['Playlists',self.key]:
            return self.reply(200,dict(OpenAccess=self.row['public'],Shares=[],ItemIds=self.row['ids']))
        elif self.parts==['Playlists',self.key,'Users']:
            return self.reply(200,[])
        elif self.parts==['Playlists',self.key,'Items']:
            rows = [dict(Id=k,PlaylistItemId=f"{self.row['revision']}-{i}")
                    for i,k in enumerate(self.row['ids'])]
        else:
            return self.reply(404)
        start = int(self.params.get('startindex',0))
        self.reply(200,dict(Items=rows[start:start+1],TotalRecordCount=len(rows)))

    def do_POST(self):
        if not self.route() or self.params or self.parts not in (['Playlists'],['Playlists',self.key]):
            return self.reply(403)
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        self.server.posts.append(body)
        fields = {'Name','Ids','IsPublic','Users'}
        if not self.key:
            fields.update(('UserId','MediaType'))
        if (set(body)!=fields or body['IsPublic'] is not False or body['Users']!=[]
                or body.get('UserId',self.actor)!=self.actor or body.get('MediaType','Audio')!='Audio'
                or not set(body['Ids']) <= {r['Id'] for r in self.server.audio}):
            return self.reply(403)
        key = self.key or format(100+len(self.server.playlists),'032x')
        self.server.playlists[key] = dict(owner=self.actor,name=body['Name'],ids=body['Ids'],
                                          public=False,revision=len(self.server.posts))
        if self.server.drop:
            self.server.drop = False
            self.close_connection = True
            return
        self.reply(204 if self.key else 200,None if self.key else dict(Id=key))


class Transmission(unittest.TestCase):
    def setUp(self):
        self.api = FakeJellyfin()
        thread = Thread(target=self.api.serve_forever,args=(.01,),daemon=True)
        thread.start()
        self.addCleanup(self.api.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.api.shutdown)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        tracks = [dict(fileId=k,title=k,artist=k.upper(),durationMs=180000,
                       playable=True,familyApproved=True,energy=60) for k in 'abc']
        files = {k:dict(root='library',rel=k+'.opus',seconds=180) for k in 'abc'}
        self.session = dict(url='https://fake.invalid',token='session-a',privateVerified=True,
                            serverId='fiction',version='test')
        cfg = dict(url=self.session['url'],users={OWNER:'A',OTHER:'B'},key='server-key')
        send = requests.Session.send

        def loopback(client, prepared, **kwargs):
            self.assertTrue(prepared.url.startswith('https://fake.invalid/'))
            self.assertFalse(kwargs['allow_redirects'])
            self.assertFalse(client.trust_env)
            header = prepared.headers.pop('Authorization')
            token = next(t for t in self.api.sessions if f'Token="{t}"' in header)
            prepared.headers['X-Emby-Token'] = token
            prepared.url = prepared.url.replace('https://fake.invalid',f'http://127.0.0.1:{self.api.server_port}',1)
            return send(client,prepared,**kwargs)

        for change in (patch('personal_access.account',return_value='account-a'),
                       patch.object(sync.m,'STATE',Path(temp.name)),
                       patch.object(sync.library_ui,'data',dict(files=files)),
                       patch.object(sync.jelly_config,'connection',return_value=cfg),
                       patch.dict(sys.modules,playlist_catalog=SimpleNamespace(tracks=lambda:tracks)),
                       patch.dict(os.environ,JELLYFIN_MUSIC_PATH='/music'),
                       patch.object(requests.Session,'send',loopback)):
            change.start()
            self.addCleanup(change.stop)
        community.init()
        sync.plans.clear()
        self.app = Flask(__name__)
        self.app.register_blueprint(playlist_ui.bp)
        self.app.register_blueprint(sync.bp)
        self.app.config['PLAYLIST_OWNER_SESSION'] = lambda:self.session
        self.client = self.app.test_client()
        self.spec = {}
        self.save('ba')

    def save(self,order):
        options = dict(name='Route en famille',profileIds=['local'],count=2,
                       excluded=['c'],order=list(order))
        result = self.client.post('/api/playlists/preview',json={**options,**self.spec})
        self.assertEqual(result.status_code,200,result.data)
        self.spec = dict(draftId=result.json['draftId'],revision=result.json['revision'],owner=OWNER)
        saved = self.client.post('/api/playlists/save',json=self.spec)
        self.assertEqual(saved.status_code,200,saved.data)
        self.assertEqual([r['fileId'] for r in saved.json['tracks']],list(order))
        self.assertEqual(self.client.get('/api/playlists').json['drafts'],[saved.json])
        self.assertIn('consent-required',self.post('preview')['blockers'])
        self.post('consent',profileId='local',grant=True,confirm=True)

    def post(self,action,code=200,**body):
        response = self.client.post('/api/playlists/jellyfin/'+action,json={**self.spec,**body})
        self.assertEqual(response.status_code,code,response.data)
        self.assertNotIn(b'session-a',response.data)
        return response.json

    def apply(self,plan,code=200):
        return self.post('apply',code,simulationId=plan['simulationId'],confirm=True)

    def test_create_response_lost(self):
        plan = self.post('preview')
        self.assertEqual(plan['action'],'create')
        self.assertEqual(plan['intervalHours'],0)
        self.assertEqual([d['itemId'] for d in plan['differences']],[SECOND,FIRST])
        self.assertFalse(self.api.posts)
        self.api.drop = True
        self.assertEqual(self.apply(plan,409)['error'],'verification-required')
        sync.plans.clear()
        self.apply(plan,409)
        self.assertIn('creation-uncertain',self.post('preview')['blockers'])
        recover = self.post('recover')
        self.assertEqual(recover['action'],'reconcile')
        self.assertTrue(self.apply(recover)['verified'])
        self.assertEqual(self.post('preview')['action'],'unchanged')
        self.assertEqual(len(self.api.posts),1)
        self.assertEqual(len(self.api.playlists),1)
        for private in [OTHER,'reasons','favorites','/music','warnings','profileIds']:
            self.assertNotIn(private,json.dumps(self.api.posts))

    def test_uncertain_creation_with_manual_edit(self):
        plan = self.post('preview')
        self.api.drop = True
        self.apply(plan,409)
        recover = self.post('recover')
        self.assertEqual(recover['action'],'reconcile')
        row, = self.api.playlists.values()
        row['ids'].reverse()
        self.assertEqual(self.apply(recover,409)['error'],'remote-change')
        self.assertFalse(self.post('recover')['canApply'])
        self.assertIn('creation-uncertain',self.post('preview')['blockers'])
        self.assertEqual(len(self.api.posts),1)
        self.assertEqual(row['ids'],[FIRST,SECOND])

    def test_update_response_lost_and_restore(self):
        self.assertTrue(self.apply(self.post('preview'))['verified'])
        old = self.spec
        self.save('ab')
        self.post('preview',409,**old)
        update = self.post('preview')
        self.assertEqual(update['action'],'update')
        self.api.drop = True
        self.assertEqual(self.apply(update,409)['error'],'verification-required')
        sync.plans.clear()
        row, = self.api.playlists.values()
        self.assertEqual(row['ids'],[FIRST,SECOND])
        self.assertEqual(self.post('preview')['action'],'unchanged')
        self.assertEqual(len(self.api.posts),2)
        restore = self.post('restore')
        self.assertEqual(restore['action'],'restore')
        self.assertTrue(self.apply(restore)['verified'])
        row, = self.api.playlists.values()
        self.assertEqual(row['ids'],[SECOND,FIRST])
        row['ids'].reverse()
        self.assertIn('manual-change',self.post('preview')['blockers'])
        row['public'] = True
        self.assertEqual(self.post('preview')['action'],'blocked')
        self.assertEqual(len(self.api.posts),3)

    def test_group_consent_is_per_profile_and_revision(self):
        group = [OWNER,OTHER]
        scope = dict(actor='group-browser',profileIds=group,consents={p:group for p in group})
        self.app.config['PLAYLIST_ACCESS'] = lambda:scope
        for uid in group:
            files = {k:dict(itemId=row['Id'],duration=180000,rejected=False,
                            plays=0,favorite=k==('a' if uid==OWNER else 'b'))
                     for k,row in zip('abc',self.api.audio)}
            community.store(playlist_ui.personal.prefix(uid)+'playlistTracks',
                            dict(server=self.session['url'],updated=time.time(),files=files))
        options = dict(name='Route en famille',profileIds=group,count=2,order=['a','b'])
        draft = self.client.post('/api/playlists/preview',json=options)
        self.assertEqual(draft.status_code,200,draft.data)
        self.spec = dict(draftId=draft.json['draftId'],revision=draft.json['revision'],owner=OWNER)
        self.assertEqual(self.client.post('/api/playlists/save',json=self.spec).status_code,200)
        self.post('consent',profileId=OWNER,grant=True,confirm=True)
        self.assertIn('consent-required',self.post('preview')['blockers'])
        self.post('consent',409,profileId=OTHER,grant=True,confirm=True)
        self.session['token'] = 'session-b'
        self.post('consent',profileId=OTHER,grant=True,confirm=True)
        self.assertIn('wrong-owner',self.post('preview')['blockers'])
        self.session['token'] = 'session-a'
        ready = self.post('preview')
        self.assertTrue(ready['canApply'])
        self.session['token'] = 'session-b'
        self.post('consent',profileId=OTHER,grant=False,confirm=True)
        self.session['token'] = 'session-a'
        self.assertEqual(self.apply(ready,409)['error'],'consent-required')
        self.assertFalse(self.api.posts)
        scope['consents'].pop(OTHER)
        self.assertTrue(all(d['profileIds']==['local'] for d in self.client.get('/api/playlists').json['drafts']))
        self.post('preview',403)

    def test_isolation_and_revalidation(self):
        other = self.app.test_client()
        with patch('personal_access.account',return_value='account-b'):
            self.assertEqual(other.get('/api/playlists').json['drafts'],[])
            denied = other.post('/api/playlists/jellyfin/preview',json=self.spec)
        self.assertEqual(denied.status_code,404)
        self.session['token'] = 'session-b'
        self.assertIn('wrong-owner',self.post('preview')['blockers'])
        self.session['token'] = 'session-a'
        self.session['privateVerified'] = False
        restricted = self.post('preview')
        self.assertTrue(restricted['readOnly'])
        self.assertFalse(restricted['canApply'])
        self.assertEqual(restricted['matches'],['matched','matched'])
        self.assertFalse(self.api.posts)
        self.session['privateVerified'] = True
        plan = self.post('preview')
        self.post('apply',409,simulationId=plan['simulationId'],confirm=False)
        self.api.audio.append(dict(self.api.audio[0],Id=format(33,'032x')))
        self.assertEqual(self.post('preview')['ambiguities'],[1])
        self.apply(plan,409)
        self.api.audio.pop()
        self.api.audio.pop(0)
        self.assertEqual(self.post('preview')['exclusions'],[1])
        self.post('consent',profileId='local',grant=False,confirm=True)
        self.apply(plan,409)
        self.assertFalse(self.api.posts)


if __name__=='__main__':
    unittest.main()
