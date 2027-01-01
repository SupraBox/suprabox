"""Offline catalog snapshots. Media payloads are disposable placeholders."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask
import access_policy
import catalog
import library_ui as lib
import pipeline as m
import unified_catalog as uc


class Unified(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        for ctx in (patch.multiple(m, STATE=base, ARCHIVE=base/'archive', LIBRARY=base/'library'),
                    patch.multiple(lib, data=dict(files={}), albums={}, state=dict(revision=0)),
                    patch.object(lib, '_preheat'), patch.object(lib.insights, 'record')):
            ctx.start()
            self.addCleanup(ctx.stop)
        m.LIBRARY.mkdir()
        m.ARCHIVE.mkdir()
        self.rows = {}
        app = Flask(__name__)
        app.testing = True
        app.before_request(access_policy.guard)
        app.after_request(access_policy.restrict_response)
        app.register_blueprint(lib.bp)
        self.client = app.test_client()
        self.actor = patch.object(access_policy.accounts, 'current_user', return_value=dict(
            id='user', username='Demo', role='user', provider='local'))
        self.actor.start()
        self.addCleanup(self.actor.stop)

    def add(self, name, **tags):
        codec = {'.flac':'FLAC', '.mp3':'MP3', '.opus':'Opus'}[Path(name).suffix]
        root = 'archive' if codec=='FLAC' else 'library'
        path = catalog.ROOTS()[root]/name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_bytes(b'fixture')
        fid = catalog.key(root+'/'+name)
        row = dict(id=fid, root=root, rel=name, codec=codec, stamp=catalog.stamp(path),
                   album='Lumière', artist='Essai', title='Un', year='2002', release='cd',
                   trackid='one', recording='recording', seconds=180, disc=1, n=1, total=1,
                   discs=1, channels=2, rate=44100, bits=16, gain=True, kbps=192)
        self.rows[fid] = dict(row, **tags)
        return fid

    def install(self):
        lib._install(dict(layout='single-archive', time=1, files=dict(self.rows), errors=[]))
        return lib.data['identities']

    def test_retag_scope_and_shared_scores(self):
        a=self.add('a.flac',fp='a')
        b=self.add('a.opus',fp='b')
        c=self.add('c.flac',release='separate',trackid='two',fp='c')
        d=self.add('c.opus',release='separate',trackid='two',fp='d')
        with patch('acoustic.check',return_value=('ok',99)) as compare:
            initial=self.install()
            compare.reset_mock()
            self.rows[a]=dict(self.rows[a],title='Edited')
            with patch.object(uc,'partitions',wraps=uc.partitions) as parts:
                lib._install(dict(time=2,files=dict(self.rows),errors=[]),{a:a})
                self.assertEqual(len(parts.call_args.args[0]),2)
                self.assertEqual(lib.data['identities'],initial)
                self.assertIs(lib.data['identities'][c],initial[c])
                compare.assert_not_called()
            self.rows[a]=dict(self.rows[a],trackid='two')
            previous=lib.data
            lib._install(dict(time=3,files=dict(self.rows),errors=[]),{a:a})
            self.assertEqual(lib.data['identities'][d]['matchIssue'],'ambiguous-track')
            full=dict(files=dict(self.rows))
            uc.build(full,{},previous)
            self.assertEqual({k:v['matchIssue'] for k,v in full['identities'].items()},
                             {k:v['matchIssue'] for k,v in lib.data['identities'].items()})

    def test_persistent_rename_and_http(self):
        a = self.add('old/one.flac')
        b = self.add('one.opus')
        initial = self.install()
        self.assertEqual(initial[a]['occurrenceId'], initial[b]['occurrenceId'])
        self.assertNotEqual(initial[a]['variantId'], initial[b]['variantId'])
        legacy = next(iter(lib.albums))
        (m.ARCHIVE/'old').rename(m.ARCHIVE/'new')
        del self.rows[a]
        c = self.add('new/one.flac')
        self.assertEqual(self.install()[c], initial[a])
        lib.data = dict(files={})
        lib.init()
        self.assertEqual(lib.data['identities'][c], initial[a])
        for uid in (legacy, a, c, *(initial[a][k] for k in uc.FIELDS)):
            self.assertEqual(self.client.get('/collection?locate='+uid).json['located'], legacy)
            body = self.client.get('/collection/album/'+uid).json
            self.assertEqual(body['id'], legacy)
            self.assertNotIn('rel', body['files'][0])
            self.assertNotIn('stamp', body['files'][0])
            occurrence, = body['occurrences']
            self.assertEqual(occurrence['referenceVariantId'], initial[a]['variantId'])
            self.assertEqual(len(occurrence['variants']), 2)
        summary, = self.client.get('/collection').json['albums']
        self.assertEqual(summary['occurrenceCount'], 1)
        self.assertNotIn('occurrences', summary)
        self.assertEqual(self.client.get('/collection/album/missing').status_code, 404)

    def test_codec_replacement_and_conflict(self):
        a = self.add('one.opus')
        old = self.install()[a]
        self.rows.clear()
        b = self.add('one.mp3')
        new = self.install()[b]
        self.assertEqual(new['occurrenceId'], old['occurrenceId'])
        self.assertNotEqual(new['variantId'], old['variantId'])
        self.rows.clear()
        c = self.add('other.opus', recording='different')
        self.assertNotEqual(self.install()[c]['occurrenceId'], old['occurrenceId'])

    def test_different_audio_and_reused_path(self):
        a = self.add('one.flac', fp='stream-one')
        first = self.install()[a]
        self.rows.clear()
        b = self.add('one.opus', fp='stream-two')
        with patch('acoustic.check', return_value=('different', 0)):
            second = self.install()[b]
        self.assertNotEqual(first['occurrenceId'], second['occurrenceId'])
        self.add('one.opus', fp='stream-three')
        third = self.install()[b]
        self.assertNotEqual(second['variantId'], third['variantId'])
        self.assertNotEqual(second['occurrenceId'], third['occurrenceId'])

    def test_exact_stream_move_requires_unique_destination(self):
        a = self.add('one.flac', fp='stream')
        before = self.install()[a]
        self.rows.clear()
        b = self.add('new.flac', fp='stream')
        self.assertEqual(self.install()[b], before)
        self.rows.clear()
        self.add('copy1.flac', fp='stream')
        self.add('copy2.flac', fp='stream')
        rows = self.install()
        self.assertNotIn(before['variantId'], {item['variantId'] for item in rows.values()})
        self.assertIsNone(self.client.get('/collection?locate='+a).json['located'])

    def test_remaster_duplicates_and_repeat_recording(self):
        a = self.add('one.flac')
        b = self.add('one.opus', album='Lumière (Remastered)')
        c = self.add('one.mp3', release='other', trackid='two')
        d = self.add('two.flac', disc=2, discs=2, trackid='three')
        ids = self.install()
        self.assertEqual(len({r['occurrenceId'] for r in ids.values()}), 4)
        self.assertEqual(len({ids[k]['albumId'] for k in (a,b,c)}), 3)
        self.assertEqual(ids[a]['editionId'], ids[d]['editionId'])
        self.assertEqual(ids[b]['matchIssue'], 'mastering-conflict')
        self.assertEqual(lib.albums[catalog.key('cd')]['recommendedAction'], 'compare')
        self.rows.clear()
        for name in ('one.flac','duplicate.flac','one.opus'):
            self.add(name)
        ids = self.install()
        self.assertEqual({r['matchIssue'] for r in ids.values()}, {'duplicate-format'})
        self.assertEqual(len({r['occurrenceId'] for r in ids.values()}), 3)

    def test_authorized_projection(self):
        a = self.add('one.flac')
        b = self.add('one.opus')
        self.install()
        self.assertEqual(list(uc.playable(lib.data, available=[])), [])
        row, = uc.playable(lib.data, available=[b])
        self.assertEqual(row['fileId'], b)
        self.assertNotIn(a, json.dumps(row))
        self.assertNotIn('rel', row)
        full, = uc.playable(lib.data, available=[a,b])
        self.assertEqual(full['fileId'], a)
        self.assertEqual(full['occurrenceId'], row['occurrenceId'])
        (m.ARCHIVE/'one.flac').write_bytes(b'replaced')
        fallback, = uc.playable(lib.data, available=[a,b])
        self.assertEqual(fallback['fileId'], b)
        self.assertEqual(fallback['reason'], 'fallback-unavailable')

    def test_legacy_snapshot_and_untagged(self):
        a = self.add('one.flac', release='', trackid='', recording='')
        b = self.add('one.opus', release='', trackid='', recording='')
        catalog.persist(dict(layout='single-archive', time=1, files=self.rows, errors=[]))
        lib.init()
        ids = lib.data['identities']
        self.assertNotEqual(ids[a]['occurrenceId'], ids[b]['occurrenceId'])
        self.assertEqual(ids, json.loads((m.STATE/'catalog.json').read_text())['identities'])
        with patch.object(catalog, 'persist', side_effect=AssertionError('unexpected rewrite')):
            lib.init()

    def test_failed_publish_preserves_snapshot(self):
        self.add('one.flac')
        self.install()
        old = lib.data
        self.add('two.flac', n=2)
        with patch.object(catalog, 'persist', side_effect=OSError), self.assertRaises(OSError):
            self.install()
        self.assertIs(lib.data, old)
        self.assertEqual(old, json.loads((m.STATE/'catalog.json').read_text()))
