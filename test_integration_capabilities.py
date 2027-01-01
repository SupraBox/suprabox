"""Offline registry contract, with no mounts, accounts or services."""
import unittest
from itertools import product

from integration_capabilities import local_capabilities


class LocalCapabilities(unittest.TestCase):
    def test_all_mount_combinations(self):
        # Rows: archive; columns: library. A write-only probe is unusable.
        probes = [(False, False), (False, True), (True, False), (True, True)]
        none = []
        analysis = ['play', 'analyze']
        maintain = ['play', 'analyze', 'organize', 'restore']
        full = ['play', 'analyze', 'reencode', 'organize', 'restore']
        with_state = [
            [none,     none,     analysis, maintain],
            [none,     none,     analysis, maintain],
            [analysis, analysis, analysis, full],
            [maintain, maintain, maintain, full],
        ]
        for a, b, state in product(range(4), range(4), (False, True)):
            ar, aw = probes[a]
            lr, lw = probes[b]
            with self.subTest(archive=probes[a], library=probes[b], state=state):
                actual = local_capabilities(archive_read=ar, archive_write=aw,
                                            library_read=lr, library_write=lw,
                                            state_write=state)
                expected = with_state[a][b]
                self.assertEqual(actual, expected if state else expected[:1])

    def test_unknown_access_does_not_grant_rights(self):
        self.assertEqual(local_capabilities(
            archive_read=None, archive_write=True, library_read='false',
            library_write=True, state_write=True), [])
        self.assertEqual(local_capabilities(
            archive_read=True, archive_write='false', library_read=True,
            library_write=1, state_write=True), ['play', 'analyze'])
        self.assertEqual(local_capabilities(
            archive_read=True, archive_write=True, library_read=True,
            library_write=True, state_write='false'), ['play'])

    def test_registry_cannot_mutate_future_results(self):
        flags = dict(archive_read=False, archive_write=False, library_read=True,
                     library_write=False, state_write=True)
        local_capabilities(**flags).clear()
        self.assertEqual(local_capabilities(**flags), ['play', 'analyze'])


if __name__ == '__main__':
    unittest.main()
