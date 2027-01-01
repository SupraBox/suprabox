"""Fictional local library. Run with --bench to measure real tmpfs checks."""
from contextlib import ExitStack
from pathlib import Path
import hashlib
import json
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from flask import Flask

import catalog
import community
import library_ui as lib
import performance
import pipeline
import playlist_audio
import playlist_profiles
import playlist_ui as ui


class Index(unittest.TestCase):
    def setUp(self):
        stack=ExitStack()
        self.addCleanup(stack.close)
        self.root=Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(patch.multiple(pipeline,LIBRARY=self.root,STATE=self.root))
        stack.enter_context(patch.dict(community.cache,{},clear=True))
        stack.enter_context(patch.dict(lib.state,revision=1))
        self.actor='alice'
        self.scope=dict(actor='local',profileIds=['local'])
        stack.enter_context(patch.object(ui.privacy,'account',side_effect=lambda:self.actor))
        stack.enter_context(patch.object(ui.privacy,'owner',return_value=None))
        stack.enter_context(patch.object(playlist_profiles.jelly_config,'connection',
                           return_value=dict(url='fake',key='test',users={'demo':'Demo'})))
        self.files={}
        self.albums={}
        stack.enter_context(patch.object(lib,'data',dict(files=self.files)))
        stack.enter_context(patch.object(lib,'albums',self.albums))
        app=Flask(__name__)
        app.testing=True
        app.config['PLAYLIST_ACCESS']=lambda:self.scope
        app.register_blueprint(ui.bp)
        self.client=app.test_client()

    def populate(self,n):
        for i in range(n):
            key=f'{i:032x}'
            path=self.root/(key+'.opus')
            path.touch()
            item=dict(id=key,stamp=catalog.stamp(path),title=f'Song {i}',artist=f'Artist {i%150}',
                      genre='rap' if i%2 else 'rock',disc=1,n=i%12+1,rel=path.name,root='library',
                      seconds=150,originalYear=2000,codec='Opus')
            self.files[key]=item
            self.albums.setdefault(i//12,dict(files=[]))['files'].append(item)

    def call(self,ids=None):
        return self.client.post('/api/playlists/suggestions',json=dict(profileIds=ids or ['local']))

    def test_revision_and_disk_guards(self):
        self.populate(12)
        with patch.object(performance,'cache') as metrics,patch.object(catalog,'checked',side_effect=AssertionError):
            first=self.call().json
            self.assertEqual(self.call().json,first)
            self.assertEqual([c.args for c in metrics.call_args_list],
                             [('playlist_inventory',False),('playlist_inventory',True)])
            self.files.clear()
            lib.state['revision']+=1
            self.assertEqual(self.call().json,{'suggestions':[]})
            metrics.assert_called_with('playlist_inventory',False)

    def test_index_changed_during_build(self):
        self.populate(3)
        def refresh(records):
            lib.state['revision']+=1
            return {}
        with patch.object(playlist_audio,'cached_many',side_effect=refresh):
            self.assertEqual(self.call().status_code,400)
        self.assertEqual(self.call().status_code,200)

    def test_private_notes(self):
        self.populate(4)
        with patch.object(playlist_audio,'cached_many',return_value={k:{'energy':60} for k in self.files}):
            self.assertNotIn('Route en famille',str(self.call().json))
            for fid,f in self.files.items():
                stamp=hashlib.sha256(json.dumps(f['stamp']).encode()).hexdigest()
                with self.client.application.test_request_context(),ui.database() as (db,actor):
                    db.execute('INSERT INTO notes VALUES (?,?,?,?)',(actor,fid,stamp,'["family"]'))
            self.assertIn('Route en famille',str(self.call().json))
            self.actor='bob'
            self.assertNotIn('Route en famille',str(self.call().json))
            self.assertTrue(all('notes' not in t for t in playlist_profiles.inventory(indexed=True)))

    def test_profile_changes(self):
        self.populate(10)
        self.scope.update(profileIds=['demo'])
        key='account:alice:user:demo:playlistTracks'
        item=next(iter(self.files))
        data=dict(updated=time.time(),server='fake',files={item:dict(itemId='id',rejected=False,
                                                                   plays=1,favorite=True)})
        community.cache[key]=(0,data)
        result=self.call(['demo']).json['suggestions']
        self.assertTrue(result and all(r['count']==1 for r in result))
        data['files'][item]['rejected']=True
        self.assertFalse(self.call(['demo']).json['suggestions'])
        self.assertEqual(self.call(['local','demo']).status_code,403)
        data['updated']-=86401
        self.assertEqual(self.call(['demo']).status_code,400)
        self.scope.update(profileIds=['local'])
        self.assertEqual(self.call(['demo']).status_code,403)

    def test_audio_update_and_strict_read(self):
        self.populate(3)
        with patch.object(performance,'cache') as metrics:
            self.call()
            self.call()
            metrics.assert_called_with('playlist_inventory',True)
            playlist_audio._database().touch()
            self.call()
            metrics.assert_called_with('playlist_inventory',False)
            playlist_profiles.invalidate_inventory()
            self.call()
            metrics.assert_called_with('playlist_inventory',False)
        path=self.root/next(iter(self.files.values()))['rel']
        path.unlink()
        self.assertEqual(len(playlist_profiles.inventory()),2)

    def bench(self):
        self.populate(5000)
        checked=catalog.checked
        calls=0
        def count(f):
            nonlocal calls
            calls+=1
            return checked(f)
        with patch.object(catalog,'checked',count):
            for i in range(3):
                calls=0
                start=time.perf_counter()
                response=self.call()
                self.assertEqual(response.status_code,200)
                print(f'5000 files, run {i+1}: {(time.perf_counter()-start)*1000:.1f} ms, checked={calls}',response.json)


if __name__=='__main__':
    if '--bench' in sys.argv:
        case=Index()
        case.setUp()
        try:
            case.bench()
        finally:
            case.doCleanups()
    else:
        unittest.main()
