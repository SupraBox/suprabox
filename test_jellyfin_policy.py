"""Jellyfin master switch with real Flask dispatch and local-only synthetic state."""
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from flask import Flask, g
import requests

import community
import jelly
import jelly_config as jc
import library_ui
import listen_history
import module_policy
import personal
import pipeline
import playlist_dynamic as dynamic
import playlist_session as session
import playlist_sync as sync
import playlist_ui


FID = 'a'*32
ACTOR = 'b'*32
URL = 'https://fixture.invalid'
CFG = dict(users={ACTOR:'Test'}, url=URL, key='management')
OWNER = dict(actor=ACTOR, token='owner', deviceId='device', url=URL, serverId='server')


class JellyfinSwitch(unittest.TestCase):
    def setUp(self):
        def start(ctx):
            obj = ctx.start()
            self.addCleanup(ctx.stop)
            return obj

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        start(patch.multiple(pipeline, STATE=root, LIBRARY=root))
        start(patch.dict(os.environ, SUPRABOX_SANDBOX='0'))
        start(patch.object(community, 'cache', {}))
        start(patch.object(jc, 'connection', return_value=CFG))
        start(patch.object(jelly, 'notifications', True))
        start(patch('personal_access.account', return_value='alice'))
        self.http = start(patch('requests.Session.request', side_effect=AssertionError('HTTP')))
        self.quick = start(patch('http.client.HTTPSConnection.request', side_effect=AssertionError('HTTPS')))
        self.app = Flask(__name__)
        self.app.testing = True
        self.owner = Mock(return_value=OWNER)
        self.app.config['PLAYLIST_OWNER_SESSION'] = self.owner
        for bp in (jc.bp, session.bp, listen_history.bp):
            self.app.register_blueprint(bp)
        self.client = self.app.test_client()
        self.switch(False)

    def tearDown(self):
        self.http.assert_not_called()
        self.quick.assert_not_called()

    def switch(self, value):
        community.cache[module_policy.STORE] = (time.time(), {'jellyfin':value})

    def test_notifications_and_admin(self):
        self.assertTrue(jc.configured())
        self.assertFalse(jelly.enabled())
        self.assertEqual(self.client.post('/admin/jellyfin', json=dict(action='test', url=URL)).status_code, 409)
        jelly.notify([pipeline.LIBRARY/'song.opus'], 'Created')
        self.assertEqual(jelly.request_music_scan(), 'Désactivé')
        self.assertFalse(jelly.queue().exists())
        self.switch(True)
        jelly.retry()
        self.assertTrue(jelly.enabled())
        jelly.queue().mkdir()
        path = jelly.queue()/'existing.json'
        path.write_text('[]')
        self.switch(False)
        jelly.retry()
        self.assertEqual(path.read_text(), '[]')

    def test_stop_between_pages_and_scan_requests(self):
        self.switch(True)
        def page(*args, **kwargs):
            self.switch(False)
            response = Mock(status_code=200)
            response.json.return_value = dict(Items=[dict(Id='one')], TotalRecordCount=2)
            return response
        client = Mock()
        client.get.side_effect = page
        with self.assertRaises(requests.RequestException):
            list(personal._items(client, URL, {}, ACTOR))
        client.get.assert_called_once()
        with self.assertRaises(ValueError):
            list(personal.fetch_for_owner(ACTOR, OWNER, CFG))
        self.switch(True)
        def folders(*args, **kwargs):
            self.switch(False)
            response = Mock(status_code=200)
            response.json.return_value = [dict(ItemId=ACTOR, CollectionType='music', Locations=['/music'])]
            return response
        with patch('jelly.requests.get', side_effect=folders), self.assertRaises(requests.RequestException):
            jelly._request_scan(CFG, Path('/music'))

    def test_quick_connect_and_reused_transport(self):
        path = '/api/playlists/session'
        self.assertFalse(self.client.get(path).json['available'])
        self.assertFalse(self.client.post(path+'/check').json['connected'])
        self.assertEqual(self.client.post(path+'/start', base_url=URL).status_code, 409)
        self.assertFalse(session._revoke(OWNER))
        with self.assertRaises(session.Refused):
            session._call(URL, '/Items')
        with self.app.test_request_context():
            with self.assertRaises(sync.Blocked):
                sync.session_api()
            sync.tick(Mock(side_effect=AssertionError('schedule')))
        self.owner.assert_not_called()
        transport = object.__new__(sync.Transport)
        transport.url, transport.headers, transport.writable = URL, {}, True
        for method in ('GET', 'POST'):
            with self.assertRaisesRegex(sync.Blocked, 'jellyfin-disabled'):
                transport.call(method, '/Playlists')

    def test_local_history_and_favorite_without_replay(self):
        send = Mock(return_value='sent')
        self.app.config['LISTEN_CONNECTION'] = lambda *_: ('destination', send)
        def post(path, **body):
            return self.client.post('/api/listens'+path, json=body)
        self.switch(True)
        for service in ('history','jellyfin'):
            self.assertEqual(post('/consent', service=service, enabled=True).status_code, 204)
        self.switch(False)
        file = dict(id=FID, stamp=[1], root='library', codec='Opus', rel='song.opus')
        with patch.object(library_ui, 'data', dict(files={FID:file})), patch.object(
                listen_history, 'track', return_value=dict(fileId=FID, durationMs=120000)):
            self.assertTrue(post('', eventId=FID, id=FID, playedMs=90000,
                                 durationMs=120000, reason='stop').json['qualified'])
            favorite = post('/favorites', ids=[FID], liked=True).json['favorites'][FID]
            self.assertEqual(favorite['status'], 'local')
            self.assertTrue(favorite['liked'])
            data = self.client.get('/api/listens?connections=1').json
            self.assertFalse(data['enabled']['jellyfin'])
            self.assertEqual(len(data['events']), 1)
            self.assertEqual(data['outbox'], {})
            self.assertEqual(post('/flush').json['sent'], 0)
            self.switch(True)
            self.assertEqual(post('/flush').json['sent'], 0)
        send.assert_not_called()
        self.owner.assert_not_called()

    def test_disable_during_flush_keeps_previous_records(self):
        def send(*args):
            self.switch(False)
            return 'sent'
        adapter = Mock(side_effect=send)
        self.app.config['LISTEN_CONNECTION'] = lambda *_: ('destination', adapter)
        self.switch(True)
        with patch.object(library_ui, 'data', dict(files={FID:dict(stamp=[1])})), patch.object(
                listen_history, 'track', return_value=dict(fileId=FID, durationMs=120000)):
            for service in ('history','jellyfin'):
                self.assertEqual(self.client.post('/api/listens/consent', json=dict(
                    service=service, enabled=True)).status_code, 204)
            for event in (FID, ACTOR):
                self.client.post('/api/listens', json=dict(eventId=event, id=FID,
                                 playedMs=90000, durationMs=120000, reason='stop'))
            self.assertEqual(self.client.post('/api/listens/flush').json['sent'], 1)
            self.assertEqual(self.client.post('/api/listens/flush').json['sent'], 0)
            adapter.assert_called_once()
            self.assertEqual(self.client.get('/api/listens').json['outbox'], {'sent':1, 'pending':1})

    def test_schedule_skips_remote_only(self):
        with self.app.app_context(), patch.object(dynamic, 'enabled', return_value=True), \
                patch.object(session, 'scheduled_owner') as owner, patch.object(dynamic, 'rotate') as rotate:
            g.playlist_scope = dict(actor='alice', accountKey='alice', profileIds=['local'])
            with playlist_ui.database() as (db, actor):
                for key in ('local', 'linked', 'profile'):
                    body = json.dumps([dict(profileIds=[ACTOR if key=='profile' else 'local']), {}])
                    db.execute('INSERT INTO drafts VALUES (?,?,1,1,0,?)', (actor,key,body))
                    job = dict(rev=1, next=0, days=1)
                    if key=='linked':
                        job.update(link='remote', waiting=True)
                    dynamic.write_job(db,actor,key,job)
            dynamic.review_saved(self.app)
            dynamic.review_one('alice','linked',{})
            dynamic.tick(self.app)
            rotate.assert_called_once_with('local', 1)
            self.switch(True)
            dynamic.tick(self.app)
            owner.assert_not_called()
            for key in ('linked','profile'):
                job = dynamic.read(key)[3]
                self.assertFalse(job['waiting'])
                self.assertGreater(job['next'], time.time())
