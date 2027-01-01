"""Run from the repository root with python3 -B -m unittest prototype.test_playlist_flow."""
import unittest
from prototype.playlists import preview as select
from jellyfin_playlists import preview as simulate


class GroupPlaylist(unittest.TestCase):
    def test_family_trip(self):
        # Both listeners approve the group, only one owns the private destination.
        a, b, x, y = [format(i, '032x') for i in range(1, 5)]
        group = [a, b]
        profiles = {
            a: dict(available=list('abcd'), consent=group, favorites=['a'], plays={'a': 800}),
            b: dict(available=list('abc'), consent=group, favorites=['b']),
        }
        tracks = [dict(fileId=k, recordingId=None, title=k, artist=k.upper(),
                       durationMs=180000, playable=True, familyApproved=k != 'c', energy=60)
                  for k in 'abcd']
        draft = select('Route en famille', profiles, tracks, year=2026, count=4, order=['b', 'a'])
        self.assertEqual([t['fileId'] for t in draft['tracks']], ['b', 'a'])
        self.assertTrue(draft['warnings'])
        files = {k:dict(root='library', rel=k+'.opus', seconds=180) for k in 'ab'}
        songs = [dict(Id=key, Type='Audio', Path='/music/'+k+'.opus', RunTimeTicks=1800000000)
                 for k,key in zip('ab',[x,y])]

        def read(path, **params):
            self.assertEqual(path, '/Items')
            self.assertEqual(params['userId'], a)
            rows = songs if params['includeItemTypes']=='Audio' else []
            return dict(Items=rows, TotalRecordCount=len(rows))

        def plan():
            return simulate(draft, get=read, files=files, root='/music', owner=a, actor=a,
                            allowed=set(group), consents={a:set(group)},
                            capabilities={'private','read-back','owner-session'})

        initial = plan()
        self.assertEqual(initial['action'], 'create')
        self.assertTrue(initial['reviewRequired'])
        self.assertEqual(initial['proposed'], dict(name='Route en famille', ids=[y,x], public=False, shares=[]))
        for private in [a, b, 'reasons', 'profileIds', 'plays']:
            self.assertNotIn(private, str(initial))
        songs.pop()
        self.assertEqual(plan()['action'], 'blocked')
