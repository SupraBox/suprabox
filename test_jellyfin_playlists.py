"""Fixture-only tests. No credentials, network or filesystem state."""
import unittest
from copy import deepcopy
from jellyfin_playlists import preview

owner, a, b, song, other, release, rec, album, playlist, entry, extra = [
    format(i, '032x') for i in range(1,12)]


class Reader:
    def __init__(self):
        self.calls = []
        self.rows = dict(Playlist=[], MusicAlbum=[dict(Type='MusicAlbum', Id=album,
            ProviderIds=dict(MusicBrainzAlbum=release))], Audio=[
            dict(Type='Audio', Id=song, Path='/music/a', AlbumId=album, IndexNumber=1,
                 ParentIndexNumber=1, ProviderIds=dict(MusicBrainzTrack=rec), RunTimeTicks=100000000),
            dict(Type='Audio', Id=other, Path='/music/b', RunTimeTicks=100000000)])
        self.meta = dict(OpenAccess=False, Shares=[], ItemIds=[other])
        self.entries = [dict(Id=other, PlaylistItemId=entry)]

    def __call__(self, path, **params):
        self.calls.append(path)
        if path == '/Playlists/'+playlist:
            return self.meta
        if path == '/Playlists/'+playlist+'/Users':
            return []
        assert params['userId'] == owner and not params['enableUserData']
        if path == '/Items':
            rows = self.rows[params['includeItemTypes']]
        else:
            assert path == '/Playlists/'+playlist+'/Items'
            rows = self.entries
        start = params['startIndex']
        return dict(Items=rows[start:start+1], TotalRecordCount=len(rows))


class Simulation(unittest.TestCase):
    def setUp(self):
        self.api = Reader()
        self.draft = dict(name='Mix', profileIds=[a,b], warnings=['private warning'],
            tracks=[dict(fileId=x, recordingId=rec if x=='a' else None, artist='Artist',
                         title='Same', durationMs=10000, reasons=['secret']) for x in 'aba'])
        files = {x:dict(root='library', rel=x, seconds=10, disc=1, n=1) for x in 'ab'}
        files['a'].update(recording=rec, release=release)
        self.args = dict(get=self.api, files=files, root='/music', owner=owner, actor=owner,
                         allowed={owner,a,b}, consents={owner:{a,b}},
                         capabilities={'private','read-back','owner-session'})

    def plan(self, **kw):
        return preview(self.draft, **{**self.args, **kw})

    def bind(self):
        self.api.rows['Playlist'] = [dict(Type='Playlist', Id=playlist, Name='Mix')]
        return dict(owner=owner, playlist=playlist, name='Mix', ids=[other],
                    entries=[entry], public=False, shares=[])

    def test_track_and_recording(self):
        self.args['files']['a']['trackid']=extra
        row=self.api.rows['Audio'][0]
        row['ProviderIds']=dict(MusicBrainzTrack=extra,MusicBrainzRecording=rec)
        self.assertEqual(self.plan()['action'],'create')
        row['ProviderIds']['MusicBrainzTrack']=other
        self.assertIn('edition-conflict',self.plan()['matches'])

    def test_create_private_order(self):
        original = deepcopy(self.draft)
        result = self.plan()
        self.assertEqual(result['action'],'create')
        self.assertEqual(result['proposed'],dict(name='Mix', ids=[song,other], public=False, shares=[]))
        self.assertEqual(result['matches'],['matched','matched','duplicate'])
        self.assertTrue(result['reviewRequired'])
        self.assertEqual(original,self.draft)
        for word in [a,b,'secret','private warning','/music']:
            self.assertNotIn(word,str(result))

    def test_access(self):
        for args in [dict(consents={owner:{a}}),dict(consents={b:{a,b}}),
                     dict(actor=b),dict(capabilities=set()),dict(allowed={a,b})]:
            self.assertEqual(self.plan(**args)['action'],'blocked')
        self.assertFalse(self.api.calls)

    def test_editions(self):
        rows = self.api.rows['Audio']
        rows.append(dict(rows[0], Id=extra, Path='/music/alternate'))
        self.assertEqual(self.plan()['action'],'create')
        rows[0].pop('Path')
        self.assertEqual(self.plan()['action'],'create')
        rows[-1].pop('Path')
        self.assertEqual(self.plan()['matches'][0],'ambiguous')
        rows.pop()
        rows[0]['IndexNumber'] = 2
        self.assertEqual(self.plan()['matches'][0],'missing')
        rows[0]['Path'] = '/music/a'
        self.api.rows['MusicAlbum'][0]['ProviderIds']['MusicBrainzAlbum'] = extra
        self.assertEqual(self.plan()['matches'][0],'edition-conflict')

    def test_incomplete(self):
        self.draft['tracks'][0]['durationMs'] = 20000
        self.assertEqual(self.plan()['matches'][0],'duration-conflict')
        self.draft['tracks'][0]['recordingId'] = extra
        self.assertEqual(self.plan()['matches'][0],'recording-conflict')
        self.api.rows['Audio'].pop()
        self.assertEqual(self.plan()['matches'][1],'missing')
        self.assertEqual(self.plan(get=lambda *args,**kwargs:dict(Items=[],TotalRecordCount=5))['action'],'blocked')

    def test_update_restore(self):
        old = self.bind()
        self.assertEqual(self.plan()['reason'],'name-conflict')
        self.assertEqual(self.plan(baseline=old)['action'],'update')
        self.api.meta['ItemIds'] = [song,other]
        self.api.entries.insert(0,dict(Id=song,PlaylistItemId=extra))
        self.assertEqual(self.plan(baseline=old)['reason'],'manual-change')
        now = dict(old, ids=[song,other], entries=[extra,entry])
        self.assertEqual(self.plan(baseline=now)['action'],'unchanged')
        result = self.plan(baseline=now,restore=old)
        self.assertEqual(result['action'],'restore')
        self.assertEqual(result['proposed']['ids'],[other])
        self.assertEqual(self.plan(baseline=now,restore=dict(old,owner=b))['action'],'blocked')
        self.api.entries.reverse()
        self.assertEqual(self.plan(baseline=now)['action'],'blocked')

    def test_external_change(self):
        old = self.bind()
        self.api.rows['Playlist'][0]['Name'] = 'Manual'
        self.assertEqual(self.plan(baseline=old)['reason'],'manual-change')
        self.api.meta['OpenAccess'] = True
        self.assertEqual(self.plan(baseline=old)['action'],'blocked')
        self.api.meta.update(OpenAccess=False,Shares=[dict(UserId=a,CanEdit=False)])
        self.assertEqual(self.plan(baseline=old)['action'],'blocked')


if __name__ == '__main__':
    unittest.main()
