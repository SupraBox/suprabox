"""Offline catalog snapshots with disposable files and mocked acoustic evidence."""
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import catalog
import pipeline as m
from source_selection import Sources


class Selection(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        roots = patch.multiple(m, ARCHIVE=base/'archive', LIBRARY=base/'library')
        roots.start()
        self.addCleanup(roots.stop)
        self.index = {}
        self.flac = self.add('FLAC')
        self.opus = self.add('Opus')
        self.mp3 = self.add('MP3')

    def add(self, codec, **fields):
        root = 'archive' if codec == 'FLAC' else 'library'
        rel = f'{len(self.index)}.{codec.lower()}'
        path = catalog.ROOTS()[root]/rel
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b'fixture')
        fid = catalog.key(root+'/'+rel)
        f = dict(id=fid, codec=codec, root=root, rel=rel, stamp=catalog.stamp(path),
                 release='edition', recording='recording', trackid='', disc=1, n=1, discs=1, total=1,
                 seconds=100, title='Essai', artist='Exemple', row='same-display-row')
        self.index[fid] = dict(f, **fields)
        return fid

    def sources(self, *allowed):
        return Sources(self.index, available=allowed or self.index.keys())

    def test_indexed_media_and_replacement(self):
        import mutagen
        from uuid import uuid4
        release, recording = str(uuid4()), str(uuid4())
        for fid, f in self.index.items():
            path = catalog.checked(f)
            m.run(['ffmpeg','-loglevel','error','-y','-f','lavfi','-i','anullsrc=d=2', path])
            tags = mutagen.File(path, easy=True)
            tags.update(artist='Exemple', album='Essai', title='Piste', tracknumber='1',
                        musicbrainz_albumid=release, musicbrainz_trackid=recording)
            tags.save()
            f.update(catalog.read(path, f['root'], f['rel'], catalog.stamp(path)))
        s = self.sources()
        one, = s.tracks()
        self.assertEqual((one['fileId'],one['recordingId']), (self.flac,recording))
        self.assertEqual(s.tracks(compatible=['MP3'])[0]['fileId'], self.mp3)
        master = self.index[self.flac]
        path = catalog.checked(master)
        path.write_bytes(b'replacement')
        master['stamp'][:] = catalog.stamp(path)
        self.assertIsNone(s.select(self.flac, explicit=self.flac)['selectedFileId'])
        self.assertEqual(s.select(self.flac)['selectedFileId'], self.opus)

    def test_album_source_choices(self):
        from flask import Flask
        import library_ui as lib
        app=Flask(__name__)
        app.register_blueprint(lib.bp)
        album=dict(id='album',files=list(self.index.values()))
        with patch.dict(lib.data,files=self.index), patch.dict(lib.albums,album=album), patch('community.details',return_value={}):
            client=app.test_client()
            def choices():
                return client.get('/collection/album/album').get_json()['sourceChoices']
            self.assertEqual(choices()[self.opus]['selectedFileId'],self.flac)
            catalog.checked(self.index[self.flac]).unlink()
            self.assertEqual(choices()[self.mp3]['selectedFileId'],self.opus)
            self.index[self.mp3]['recording']='conflict'
            self.assertEqual(choices()[self.mp3]['selectedFileId'],self.mp3)

    def test_large_album_choices(self):
        for number in range(2,20):
            for codec in ('FLAC','Opus'):
                self.add(codec,n=number,recording=str(number))
        sources=self.sources()
        expected={fid:sources.select(fid) for fid in self.index}
        with patch.object(catalog,'checked',wraps=catalog.checked) as check:
            self.assertEqual(sources.album_choices(self.index),expected)
            self.assertEqual(check.call_count,len(self.index))
        catalog.checked(self.index[self.flac]).unlink()
        self.assertEqual(sources.album_choices(self.index)[self.opus]['selectedFileId'],self.opus)

    def test_scoped_sources(self):
        for f in self.index.values():
            f['fp']=f['id']
        for codec in ('FLAC','Opus'):
            self.add(codec,n=2,fp='irrelevant')
        with patch('acoustic.check',return_value=('ok',100)) as check:
            scoped=Sources.for_files(self.index,[self.flac])
            self.assertEqual(check.call_count,3)
            self.assertEqual(scoped.select(self.flac),self.sources().select(self.flac))
            self.index[self.opus]['trackid']='duplicate'
            self.add('Opus',release='another',trackid='duplicate')
            scoped=Sources.for_files(self.index,[self.flac])
            self.assertEqual(scoped.select(self.flac),self.sources().select(self.flac))
            self.assertEqual(scoped.select(self.flac)['issue'],'ambiguous-track')

    def test_cover_reuse_and_invalidation(self):
        import io
        from PIL import Image
        f = self.index[self.flac]
        path = catalog.checked(f)
        def image(color):
            data=io.BytesIO()
            Image.new('RGB',(800,800),color).save(data,'JPEG')
            return data.getvalue()
        with patch('catalog.mutagen.File',return_value=None) as read, patch('catalog.picture',return_value=image('red')) as pic:
            first=catalog.thumbnail(f)
            self.assertEqual(first,catalog.thumbnail(f))
            self.assertEqual(read.call_count,1)
            path.write_bytes(b'changed')
            with self.assertRaises(ValueError):
                catalog.thumbnail(f)
            f['stamp']=catalog.stamp(path)
            pic.return_value=None
            external=path.parent/'cover.jpg'
            external.write_bytes(image('blue'))
            second=catalog.thumbnail(f)
            self.assertNotEqual(first,second)
            external.write_bytes(image('green'))
            self.assertNotEqual(second,catalog.thumbnail(f))
            self.assertEqual(read.call_count,2)
            external.unlink()
            with self.assertRaises(ValueError):
                catalog.thumbnail(f)

    def test_playlist_playback_variants(self):
        import library_ui
        import playlist_ui
        from flask import Flask
        app = Flask(__name__)
        track = dict(fileId=self.opus)
        draft = dict(profileIds=['personal'], tracks=[track])
        with app.app_context(), patch.dict(library_ui.data, files=self.index):
            playlist_ui._playback_variants([draft])
            self.assertEqual(draft['coverIds'], [self.opus])
            self.assertEqual(track['fileId'], self.opus)
            self.assertEqual([f['id'] for f in track['files'] if f['automatic']], [self.flac])
            self.assertIn(self.opus, [f['id'] for f in track['files']])
            catalog.checked(self.index[self.flac]).unlink()
            playlist_ui._playback_variants([draft])
            self.assertNotIn(self.flac, [f['id'] for f in track['files']])
            app.config['PLAYLIST_ACCESS'] = lambda: {}
            scoped = dict(fileId=self.opus)
            playlist_ui._playback_variants([dict(draft, tracks=[scoped])])
            self.assertNotIn('files', scoped)

    def test_playlist_covers_distinct_and_bounded(self):
        import library_ui
        import playlist_ui
        ids = [self.flac, self.opus, self.add('FLAC', release='other'),
               self.add('Opus', release='third'), self.add('MP3', release='last')]
        self.index[ids[-1]]['album'] = 'Dernier album'
        draft = dict(profileIds=['a','b'], tracks=[dict(fileId=i) for i in ids])
        with patch.dict(library_ui.data, files=self.index):
            playlist_ui._playback_variants([draft])
        self.assertEqual(draft['coverIds'], [ids[0], ids[2], ids[3]])
        self.assertEqual(draft['tracks'][-1]['album'], 'Dernier album')

    def test_quality_and_playlist(self):
        before = deepcopy(self.index)
        s = self.sources()
        one, = s.selections()
        self.assertEqual(one['selectedFileId'], self.flac)
        self.assertEqual(len(one['sources']), 3)
        self.assertNotIn('rel', one['sources'][0])
        self.assertEqual(s.tracks()[0]['fileId'], self.flac)
        self.assertEqual(s.tracks(economy=True)[0]['fileId'], self.opus)
        self.assertEqual(s.tracks(compatible=['MP3'])[0]['fileId'], self.mp3)
        self.assertEqual(self.index, before)

    def test_explicit_and_soft_choice(self):
        s = self.sources()
        def choose(expected, reason, **options):
            result = s.select(self.opus, **options)
            self.assertEqual((result['selectedFileId'], result['reason']), (expected, reason))
        choose(self.mp3, 'explicit', explicit=self.mp3)
        choose(self.opus, 'preferred', preferred='Opus')
        choose(self.mp3, 'fallback-incompatible', compatible=['MP3'])
        choose(None, 'incompatible', explicit=self.flac, compatible=['Opus'])
        choose(None, 'incompatible', compatible=[])
        catalog.checked(self.index[self.flac]).write_bytes(b'changed')
        choose(None, 'unavailable', explicit=self.flac)
        choose(self.opus, 'fallback-unavailable')
        choose(None, 'unavailable', explicit='other')

    def test_rights_and_symlink(self):
        self.assertEqual(Sources(self.index, available=[]).tracks(), [])
        s = self.sources(self.mp3)
        self.assertEqual(s.select(self.mp3, preferred='FLAC')['reason'], 'fallback-absent')
        self.assertEqual(s.select(self.mp3, explicit=self.flac)['sources'], [])
        self.assertEqual(s.select(self.flac)['sources'], [])
        self.assertNotIn(self.opus, str(s.selections()))
        path = catalog.checked(self.index[self.mp3])
        path.unlink()
        path.symlink_to(catalog.checked(self.index[self.flac]))
        self.index[self.mp3]['stamp'] = catalog.stamp(path)
        self.assertEqual(self.sources(self.mp3).tracks(), [])

    def test_edition_occurrence_and_missing_tags(self):
        for change in (dict(release='other'), dict(release=''), dict(n=0), dict(disc=2), dict(n=2)):
            with self.subTest(change=change), patch.dict(self.index[self.mp3], change):
                s = self.sources()
                self.assertEqual(len(s.selections()), 2)
                self.assertIsNone(s.select(self.flac, explicit=self.mp3)['selectedFileId'])
        for f in self.index.values():
            f['release'] = ''
        self.assertEqual(len(self.sources().selections()), 3)

    def test_conflicts_and_non_transitive_matches(self):
        for change, reason in ((dict(recording='other'), 'recording-conflict'),
                               (dict(seconds=102.01), 'duration-conflict'),
                               (dict(seconds=float('nan')), 'unknown-duration'),
                               (dict(recording=''), 'unverified')):
            with self.subTest(change=change), patch.dict(self.index[self.mp3], change):
                decisions = self.sources().selections()
                self.assertEqual(len(decisions), 3)
                self.assertTrue(all(d['issue']==reason for d in decisions))
        self.index[self.flac]['trackid'] = 'one'
        self.index[self.mp3]['trackid'] = 'two'
        self.assertEqual(len(self.sources().selections()), 3)
        self.index[self.mp3].update(trackid='one', disc=2)
        self.assertEqual(len(self.sources().selections()), 3)

    def test_same_codec_never_hidden(self):
        other = self.add('Opus')
        s = self.sources()
        self.assertEqual(len(s.selections()), 4)
        self.assertEqual(s.select(other)['issue'], 'duplicate-format')
        self.assertEqual(s.select(other, explicit=other)['selectedFileId'], other)
        self.assertEqual(len(self.sources(self.flac, self.opus).selections()), 1)

    def test_acoustic_evidence(self):
        for f in self.index.values():
            f.update(fp='mock', recording='')
        with patch('acoustic.check', return_value=('ok', 99)):
            self.assertEqual(len(self.sources().selections()), 1)
        for f in self.index.values():
            f.update(recording='same')
        for state in ('uncertain', 'different'):
            with patch('acoustic.check', return_value=(state, 70)):
                self.assertEqual(len(self.sources().selections()), 3)


if __name__ == '__main__':
    unittest.main()
