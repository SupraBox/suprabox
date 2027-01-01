"""Offline switches for background work, including jobs queued before disabling."""
from unittest.mock import patch
import unittest
import discovery
import extensions
import module_policy
import playlist_dynamic as dynamic
import playlist_mix as mix
import playlist_sync as sync
import weekly_charts


class Switches(unittest.TestCase):
    def setUp(self):
        self.off = set()
        policy = patch.object(module_policy, 'enabled', side_effect=lambda key:key not in self.off)
        policy.start()
        self.addCleanup(policy.stop)

    def test_discovery(self):
        self.off.add('discovery')
        with patch.object(discovery.c,'store') as store, patch.object(discovery,'discography') as albums, \
             patch.object(weekly_charts,'listenbrainz') as lb, patch.object(extensions,'_load') as providers, \
             patch.object(extensions,'charts') as charts:
            discovery.scheduled_check()
            self.assertFalse(discovery.start('chart'))
            self.assertFalse(discovery.start('artists'))
            discovery.update_artist('artist',True)
            weekly_charts.refresh(self.fail)
            extensions._tick()
            for mock in (store,albums,lb,providers,charts):
                mock.assert_not_called()
        self.off={'playlists'}
        with patch.object(discovery,'start') as start, patch.object(discovery,'age',return_value=900000):
            discovery.scheduled_check()
            start.assert_called_once_with('chart')

    def test_mid_page(self):
        with patch.object(discovery.c,'remote',return_value={'items':[1],'count':2}) as remote:
            pages=discovery.pages('test',{},'items','count')
            self.assertEqual(next(pages),1)
            self.off.add('discovery')
            with self.assertRaises(InterruptedError):
                next(pages)
            self.assertEqual(remote.call_count,1)

    def test_playlists(self):
        self.off.add('playlists')
        with patch.object(dynamic,'publish') as publish, patch.object(dynamic.jelly_config,'enabled') as jelly:
            dynamic.tick(None)
            dynamic.review_saved(None)
            dynamic.review_one('actor','test',{})
            dynamic.deliver('actor','test',{}, {})
            sync.tick(None)
            publish.assert_not_called()
            jelly.assert_not_called()
        with self.assertRaises(PermissionError):
            mix.inventory(None,{},[])
        with self.assertRaises(PermissionError):
            mix.propose({},'test',[],styles=[])


if __name__=='__main__':
    unittest.main()
