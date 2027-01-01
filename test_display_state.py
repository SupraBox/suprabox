"""Private TV projection with two simulated browser owners and a disposable library."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from flask import Flask

import browser_remote as remote
import catalog
import display_state as tv
import library_ui
import pipeline
import playback
import shared_session


class Display(unittest.TestCase):
    def setUp(self):
        def use(ctx):
            self.addCleanup(ctx.stop)
            return ctx.start()

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(Flask(__name__).app_context())
        use(patch.object(pipeline, 'LIBRARY', root))
        use(patch.object(tv.time, 'monotonic', return_value=100))
        self.rooms = use(patch.object(shared_session, '_rooms', {}))
        self.devices = use(patch.object(remote, '_devices', {}))
        self.sessions = use(patch.object(remote, '_sessions', side_effect=lambda uid: {uid+'-sid'}))
        self.waves = use(patch.object(playback, '_waves', {}))
        self.index = {}
        use(patch.object(library_ui, 'data', {'files':self.index}))
        self.paths = {}
        for i, uid in enumerate(('alice','bob')):
            path = root/(uid+'-secret.flac')
            path.write_bytes(b'fixture')
            fid = catalog.key('library/'+path.name)
            self.paths[uid] = path
            self.index[fid] = dict(id=fid, stamp=catalog.stamp(path), title='Song '+str(i),
                                   root='library', rel=path.name, codec='FLAC', bits=24, rate=96000,
                                   artist='Group', trackArtist='Solo', album='Set', seconds=45)
            self.waves[uid,path,tuple(catalog.stamp(path))] = [12+i,42]
            key = uid+'-device'
            self.devices[key] = dict(uid=uid,sid=uid+'-sid',until=120,version='v',files=[fid],index=0)
            self.rooms[uid] = dict(owner=key,version='v',files=[fid],index=0,stamp=98,
                                   revision='private',playing=True,position=10000,commands=['stop'])
        self.room = self.rooms['alice']
        self.device = self.devices['alice-device']

    def test_hdmi_owner_expiry_and_rights(self):
        session=dict(device=dict(owner='alice',id='pi',receiver='0'*32),until=110,
                     display_sid='alice-sid',key=self.room['files'][0])
        self.enterContext(patch.object(tv.dlna,'sessions',{'secret':session}))
        self.enterContext(patch.object(tv.dlna.module_policy,'enabled',return_value=True))
        self.rooms.clear()
        tv.dlna._projection(session,'PLAYING',4)
        self.assertFalse(tv.snapshot('bob')['active'])
        result=tv.snapshot('alice')
        self.assertEqual((result['output'],result['positionMs']),('HDMI',4000))
        self.assertNotIn('secret',json.dumps(result))
        tv.dlna._projection(session,'PAUSED_PLAYBACK',7)
        self.assertEqual(tv.snapshot('alice')['state'],'paused')
        session['display_sid']='other'
        self.assertIsNone(tv.cover('alice'))
        self.assertFalse(tv.snapshot('alice')['active'])
        session['allowed']=lambda d,k: d=='pi' and k==session['key']
        self.assertTrue(tv.snapshot('alice')['active'])
        session['projection']=(87,1000,True)
        self.assertFalse(tv.snapshot('alice')['active'])
        tv.dlna._projection(session,'STOPPED',0)
        self.assertFalse(tv.snapshot('alice')['active'])

    def test_hdmi_without_browser_polling(self):
        import relay_core
        device = dict(owner='alice',id='pi',receiver='0'*32,relay='paired',origin='http://lan')
        parent = dict(device=device,key=self.room['files'][0],uri='stream1',offset=4,
                      display_sid='alice-sid',until=120,projection=(87,1000,True))
        pending = dict(device=device,key=self.rooms['bob']['files'][0],uri='stream2',offset=0,
                       display_sid='alice-sid',until=120)
        parent['upcoming'] = pending
        self.enterContext(patch.object(tv.dlna,'sessions',{'secret':parent}))
        self.enterContext(patch.object(tv.dlna.module_policy,'enabled',return_value=True))
        # Stale HDMI cannot fall back to the previous, still live browser session.
        self.assertFalse(tv.snapshot('alice')['active'])
        def beat(uri, relay='paired', origin='http://lan', ms=1500):
            relay_core._project(relay, origin, dict(stream=hashlib.sha256(uri.encode()).hexdigest(),
                                                   playing=True,positionMs=ms))
        beat('stream1','other')
        beat('stream1',origin='http://other')
        beat('stream1',ms=-10)
        beat('unknown')
        self.assertFalse(tv.snapshot('alice')['active'])
        beat('stream1')
        self.assertEqual(tv.snapshot('alice')['positionMs'],5500)
        beat('stream2')
        state = tv.snapshot('alice')
        self.assertEqual((state['track']['title'],state['positionMs']),('Song 1',1500))
        self.assertIsNone(state['next'])
        self.assertIs(parent['upcoming'],pending)
        self.assertEqual(parent['key'],self.room['files'][0])
        pending['display_sid']='other'
        self.assertFalse(tv.snapshot('alice')['active'])
        pending['revoked']=True
        beat('stream2',ms=2000)
        self.assertEqual(pending['projection'][1],1500)

    def cast(self, uid='alice'):
        s=dict(device=dict(owner=uid,id='pi',receiver='0'*32),until=110,
               display_sid=uid+'-sid',key=self.rooms[uid]['files'][0],
               projection=(98,10000,True))
        self.enterContext(patch.dict(tv.dlna.sessions,{uid:s}))
        self.enterContext(patch.object(tv.dlna.module_policy,'enabled',return_value=True))
        return s

    def test_guest_projection_only_on_paired_hdmi(self):
        s=self.cast('bob')
        s['device']['relay']='living'
        self.assertTrue(tv.snapshot('alice','living')['active'])
        self.assertFalse(tv.snapshot('alice','other')['active'])
        s['display_sid']='alice-sid'
        self.assertFalse(tv.snapshot('alice','living')['active'])

    def test_private_browser_is_never_projected(self):
        for uid in self.rooms:
            self.assertFalse(tv.snapshot(uid)['active'])
            self.assertIsNone(tv.cover(uid))
        s=self.cast()
        self.assertTrue(tv.snapshot('alice')['active'])
        self.assertFalse(tv.snapshot('bob')['active'])
        s['device'].update(receiver='1'*32,airplay=True)
        self.assertFalse(tv.snapshot('alice')['active'])
        self.assertIsNone(tv.cover('alice'))

    def test_isolation_and_read_only(self):
        self.cast()
        self.cast('bob')
        before = deepcopy((self.rooms,self.devices,self.waves))
        self.paths['alice'].with_suffix('.lrc').write_text('[00:01.20]Bonjour\n[00:02]/home/private')
        with patch.object(playback, 'waveform', side_effect=AssertionError):
            a = tv.snapshot('alice')
            b = tv.snapshot('bob')
        self.assertEqual(a['lyrics'],[dict(ms=1200,text='Bonjour'),dict(ms=2000,text='')])
        self.assertEqual(a['track'],dict(title='Song 0',artist='Solo',album='Set'))
        self.assertEqual(a['quality'],dict(codec='FLAC',bits=24,rate=96000))
        self.assertEqual((a['state'],a['positionMs'],a['durationMs']),('playing',12000,45000))
        self.assertEqual(b['track']['title'],'Song 1')
        self.assertEqual(b['lyrics'],[])
        self.assertEqual(b['waveform'],[13,42])
        self.assertEqual(a['waveform'],[12,42])
        for secret in ('alice','bob','private','secret','device','stop',self.room['files'][0]):
            self.assertNotIn(secret,json.dumps(a))
        self.assertEqual(before,(self.rooms,self.devices,self.waves))

    def test_duplicate_pause_and_missing(self):
        s=self.cast()
        s['projection']=(98,52000,False)
        s['upcoming']=dict(key=s['key'],until=110)
        state = tv.snapshot('alice')
        self.assertEqual(state['state'],'paused')
        self.assertEqual(state['positionMs'],45000)
        self.assertEqual(state['next'],state['track'])
        s['upcoming']['key'] = 'f'*32
        self.waves.clear()
        self.assertIsNone(tv.snapshot('alice')['next'])
        self.assertEqual(tv.snapshot('alice')['waveform'],[])
        self.paths['alice'].write_bytes(b'replaced')
        self.assertFalse(tv.snapshot('alice')['active'])

    def test_expired_or_foreign(self):
        for uid in (None,'','unknown'):
            self.assertEqual(tv.snapshot(uid)['state'],'idle')
        for change in (dict(uid='bob'),dict(sid='bob-sid'),dict(until=100),dict(version=None)):
            with patch.dict(self.device, change):
                self.assertFalse(tv.snapshot('alice')['active'])
                self.assertIsNone(tv.cover('alice'))
        self.room['owner'] = None
        self.assertFalse(tv.snapshot('alice')['active'])

    def test_change_during_read(self):
        session=self.cast()
        def change(path):
            self.assertFalse(remote._lock.locked())
            session['revoked']=True
            return []
        with patch.object(tv, '_lyrics', side_effect=change):
            self.assertEqual(tv.snapshot('alice')['state'],'idle')

    def test_bridge_album_art_matches_web_and_rechecks_access(self):
        track, ref = self.index.values()
        track['release'] = ref['release'] = 'same-edition'
        card = dict(cover=ref['id'], files=[dict(ref),dict(track)])
        self.enterContext(patch.object(library_ui, 'albums', {catalog.key(track['release']):card}))
        session = dict(device=dict(owner='alice',id='pi',receiver='0'*32),until=110,
                       allowed=lambda device, fid: True, key=track['id'])
        self.enterContext(patch.object(tv.dlna, 'sessions', {'secret':session}))
        self.enterContext(patch.object(tv.dlna.module_policy, 'enabled', return_value=True))
        tv.dlna._projection(session, 'PLAYING', 4)
        with patch.object(catalog, 'cached_thumbnail', return_value=(b'album','etag')) as cached, \
                patch.object(catalog, 'thumbnail', return_value=b'track'):
            self.assertEqual(tv.cover('alice'), b'album')
            cached.assert_called_once_with(ref)
            cached.side_effect = OSError()
            self.assertEqual(tv.cover('alice'), b'track')
            def revoke(row):
                session['allowed'] = lambda device, fid: fid == track['id']
                return b'album','etag'
            cached.side_effect = revoke
            self.assertIsNone(tv.cover('alice'))
            self.assertEqual(tv.cover('alice'), b'track')
            session['allowed'] = lambda device, fid: True
            card['files'][0]['stamp'] = ['stale']
            self.assertEqual(tv.cover('alice'), b'track')
            card['files'] = [track]
            self.assertEqual(tv.cover('alice'), b'track')
            self.assertEqual(cached.call_count, 3)

    def test_art_and_sidecar_links(self):
        self.cast()
        self.paths['alice'].with_suffix('.lrc').symlink_to(self.paths['bob'])
        self.assertEqual(tv.snapshot('alice')['lyrics'],[])
        with patch.object(catalog, 'thumbnail', return_value=b'jpeg') as thumbnail:
            self.assertEqual(tv.cover('alice'),b'jpeg')
            thumbnail.assert_called_once_with(self.index[self.room['files'][0]])
        self.paths['alice'].unlink()
        self.paths['alice'].symlink_to(self.paths['bob'])
        self.assertIsNone(tv.cover('alice'))


if __name__ == '__main__':
    unittest.main()
