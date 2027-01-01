"""Synthetic album snapshots only."""
from dataclasses import replace
import unittest

from delivery_profiles import File, Profile, Track, Volume, simulate, simulate_restore

GB = 10**9
LIB = Volume((1,), 100*GB, 40*GB, 55*GB, True)
STATE = replace(LIB, identity=(2,))
OLD = File('Album/01.opus', 11520000000, 'a'*64, True)
MASTER = File('Album/01.flac', 50*GB, 'b'*64, True)
TRACK = Track(1, 1, OLD, 360000000, (MASTER,))
MP3 = Profile('mp3')
NEW = File('Album/01.mp3', 14400001234, 'c'*64, True)
BACKUP = replace(OLD, path='batch/0')


def preview(*tracks, **options):
    tracks = tracks or (TRACK,)
    args = dict(disc_counts=(1,), occupied=[t.current.path for t in tracks],
                library=LIB, state=STATE, encoders={'libmp3lame', 'libopus'}, margin=0)
    args.update(options)
    return simulate(args.pop('profile', MP3), tracks, **args)


def restore(**options):
    args = dict(backups={OLD.path: BACKUP}, installed={NEW.path: (NEW.sha256, NEW)},
                occupied=[NEW.path], library=LIB)
    args.update(options)
    return simulate_restore(preview(), **args)


class Profiles(unittest.TestCase):
    def test_defaults_and_independent_rates(self):
        self.assertEqual(Profile.from_settings({}).describe(),
                         dict(format='opus', encoder='libopus', mode='vbr', kbps=256))
        values = dict(DELIVERY_FORMAT='mp3', OPUS_KBPS=128, MP3_KBPS=192)
        p = Profile.from_settings(values)
        self.assertEqual(p.describe()['kbps'], 192)
        self.assertEqual(replace(p, format='opus').describe()['kbps'], 128)
        self.assertNotEqual(Profile().describe(), Profile('mp3', mp3_kbps=256).describe())
        for kwargs in [dict(format='both'), dict(opus_kbps=95), dict(opus_kbps=321),
                       dict(mp3_kbps=192.0), dict(mp3_kbps=True), dict(mp3_kbps=224)]:
            with self.assertRaises(ValueError):
                Profile(**kwargs)

    def test_separate_volumes(self):
        p = preview()
        self.assertFalse(p['errors'])
        self.assertEqual(p['rows'][0]['source'], MASTER.path)
        self.assertEqual(p['backupBytes'], OLD.size)
        self.assertEqual(p['libraryDeltaBytes'], 2880000000)
        self.assertEqual([v['peakBytes'] for v in p['volumes']], [14400000000, 25920000000])
        self.assertEqual([e['type'] for e in p['events']], ['Deleted', 'Created'])

    def test_shared_volume_reservations(self):
        shared = replace(LIB, available=40320000000)
        p = preview(state=shared)
        self.assertFalse(p['errors'])
        self.assertEqual(p['volumes'][0]['peakBytes'], shared.available)
        blocked = preview(state=shared, margin=1)
        self.assertEqual(blocked['volumes'][0]['missingBytes'], 1)
        self.assertTrue(blocked['errors'])
        self.assertEqual(blocked['events'], [])
        for used, alert in [(45, 85), (55, 95)]:
            volume = replace(LIB, used=used*GB, available=41*GB)
            self.assertEqual(preview(state=volume)['volumes'][0]['alert'], alert)

    def test_inventory_and_rights(self):
        for opts in [dict(encoders=set()), dict(target='lidarr'), dict(occupied=[]),
                     dict(occupied=[OLD.path, 'album/01.MP3']), dict(disc_counts=(2,)),
                     dict(library=replace(LIB, writable=False)), dict(state=replace(STATE, writable=False))]:
            self.assertTrue(preview(**opts)['errors'])
        for changes in [dict(masters=()), dict(masters=(MASTER, MASTER)), dict(masters=(NEW,)),
                        dict(masters=(replace(MASTER, verified=False),)), dict(duration_ms=0),
                        dict(current=replace(OLD, sha256='')), dict(disc=2)]:
            self.assertTrue(preview(replace(TRACK, **changes))['errors'])
        with self.assertRaises(ValueError):
            preview(occupied=['../01.opus'])
        self.assertTrue(preview(TRACK, TRACK, disc_counts=(2,))['errors'])

    def test_mixed_album_and_reverse(self):
        second = replace(TRACK, disc=2, current=replace(NEW, path='CD2/01.mp3'))
        p = preview(TRACK, second, disc_counts=(1, 1), occupied=[OLD.path, second.current.path, 'Album/01.lrc'])
        self.assertFalse(p['errors'])
        self.assertEqual([r['action'] for r in p['rows']], ['convert', 'keep'])
        self.assertEqual(len(p['events']), 2)
        reverse = preview(replace(TRACK, current=NEW, metadata_bytes=1500), profile=Profile())
        self.assertFalse(reverse['errors'])
        self.assertEqual(reverse['estimatedBytes'], OLD.size+1500)
        self.assertEqual(reverse['rows'][0]['source'], MASTER.path)
        noop = preview(profile=Profile(), encoders=set())
        self.assertEqual(noop['volumes'], [])
        self.assertFalse(noop['events'])

    def test_restore_blocks_entire_album_if_last_copy_changed(self):
        other = replace(OLD, path='Album/02.opus')
        other_master = replace(MASTER, path='Album/02.flac')
        second = replace(TRACK, current=other, number=2, masters=(other_master,))
        plan = preview(TRACK, second, disc_counts=(2,))
        self.assertFalse(plan['errors'])
        last = replace(NEW, path='Album/02.mp3')
        result = simulate_restore(plan, library=LIB, occupied=[NEW.path, last.path],
            backups={OLD.path: BACKUP, other.path: replace(BACKUP, path='batch/1')},
            installed={NEW.path: (NEW.sha256, NEW), last.path: ('f'*64, last)})
        self.assertTrue(result['errors'])
        self.assertFalse(result['rows'])
        self.assertFalse(result['events'])

    def test_restore(self):
        result = restore()
        self.assertFalse(result['errors'])
        self.assertEqual(result['volumes'][0]['peakBytes'], OLD.size)
        self.assertEqual([e['path'] for e in result['events']], [NEW.path, OLD.path])
        for options in [dict(backups={}), dict(installed={}), dict(occupied=[]),
                        dict(occupied=[NEW.path, OLD.path.upper()]),
                        dict(backups={OLD.path: replace(BACKUP, sha256='d'*64)}),
                        dict(installed={NEW.path: ('e'*64, NEW)}),
                        dict(library=replace(LIB, available=OLD.size-1))]:
            result = restore(**options)
            self.assertTrue(result['errors'])
            self.assertEqual(result['rows'], [])
            self.assertEqual(result['events'], [])


if __name__ == '__main__':
    unittest.main()
