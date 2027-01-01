import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
from flask import Flask
import accounts
import catalog
import library_ui
import listen_history as history
import listen_services as services
import jelly_config

FID = catalog.key('library/song.opus')
TRACK = dict(fileId=FID,artist='Fiction',title='Titre',durationMs=120000)
EVENT = dict(id=FID,eventId='a'*32,playedMs=60000,durationMs=120000,reason='stop')


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.user = 'alice'
        self.app = Flask(__name__)
        self.app.testing = True
        self.app.register_blueprint(history.bp)
        self.app.register_blueprint(jelly_config.bp)
        self.client = self.app.test_client()
        self.send = Mock(return_value='sent')
        self.app.config['LISTEN_CONNECTION'] = lambda service,user:('account1',self.send)
        for obj,key,value in [(accounts,'current_user',lambda:dict(id=self.user) if self.user else None),
                              (history.pipeline,'STATE',Path(tmp.name)),
                              (history.playlist_catalog,'tracks',lambda ids:[TRACK] if FID in ids else []),
                              (library_ui,'data',dict(files={FID:dict(stamp=[1])}))]:
            change = patch.object(obj,key,value)
            change.start()
            self.addCleanup(change.stop)

    def post(self,path='',data=EVENT):
        return self.client.post('/api/listens'+path,json=data)

    def enable(self,service='history',enabled=True):
        return self.post('/consent',dict(service=service,enabled=enabled)).status_code

    def get(self):
        return self.client.get('/api/listens').json

    def test_isolation(self):
        self.assertFalse(any(self.get()['enabled'].values()))
        self.assertEqual(self.post().status_code,204)
        self.assertEqual(self.enable('jellyfin'),409)
        self.assertEqual(self.enable(),204)
        self.assertTrue(self.post().json['qualified'])
        self.assertTrue(self.post().json['duplicate'])
        self.enable('jellyfin')
        self.post('/flush')
        self.send.assert_not_called()
        self.user='bob'
        self.assertFalse(self.get()['events'])
        self.enable()
        self.assertFalse(self.post().json['duplicate'])
        self.post('/clear',dict(confirm=True))
        self.user='alice'
        self.assertEqual(len(self.get()['events']),1)
        self.enable('history',False)
        self.assertFalse(any(self.get()['enabled'].values()))
        self.assertFalse(self.get()['events'])
        self.user=None
        self.assertEqual(self.post().status_code,401)

    def test_retired_destination_is_inert(self):
        self.enable()
        self.post()
        with self.app.test_request_context():
            owner=history.privacy.account()
        with history.database() as db:
            db.execute("INSERT INTO consent VALUES (?, 'retired', 'previous')",(owner,))
            db.execute("INSERT INTO outbox VALUES (?, ?, 'retired', 'previous', 'pending')",
                       (owner,EVENT['eventId']))
            self.assertEqual(set(history.settings(db,owner)),{'history'})
        self.assertEqual(self.enable('retired'),400)
        snapshot=self.client.get('/api/listens?connections=1').json
        self.assertEqual(set(snapshot['links']),{'jellyfin'})
        self.assertEqual(snapshot['enabled'],dict(history=True,jellyfin=False))
        self.assertFalse(snapshot['outbox'])
        self.assertEqual(len(snapshot['events']),1)
        self.assertEqual(self.post('/flush').json['sent'],0)
        self.send.assert_not_called()
        self.enable('jellyfin')
        self.post(data=dict(EVENT,eventId='c'*32))
        self.assertEqual(self.get()['outbox'],dict(pending=1))
        self.enable('jellyfin',False)
        self.assertFalse(self.get()['outbox'])

    def test_threshold(self):
        self.enable()
        self.enable('jellyfin')
        self.assertFalse(self.post(data=dict(EVENT,playedMs=59999,reason='skip')).json['qualified'])
        self.assertFalse(self.get()['outbox'])
        for change in (dict(playedMs=True),dict(reason='bad'),dict(playedMs=-1),dict(durationMs=999999),dict(id='c'*32)):
            self.assertIn(self.post(data=dict(EVENT,**change)).status_code,(400,409))

    def test_resume_and_revoke(self):
        self.enable()
        for name in history.SERVICES:
            self.enable(name)
        self.post()
        self.assertEqual(self.get()['outbox'],{'pending':1})
        self.app.config['LISTEN_CONNECTION']=lambda *_:('account2',self.send)
        self.assertEqual(self.post('/flush').json['sent'],0)
        self.app.config['LISTEN_CONNECTION']=lambda *_:('account1',self.send)
        self.send.side_effect=['pending','sent']
        for expected in [0,1,0]:
            self.assertEqual(self.post('/flush').json['sent'],expected)
        self.assertEqual(self.send.call_count,2)

    def test_uncertain_and_replaced(self):
        self.enable()
        self.enable('jellyfin')
        self.post()
        self.send.side_effect=TimeoutError()
        self.post('/flush')
        self.post('/flush')
        self.send.assert_called_once()
        self.post(data=dict(EVENT,eventId='b'*32))
        library_ui.data['files'][FID]['stamp']=[2]
        self.post('/flush')
        self.assertEqual(self.get()['outbox'],dict(uncertain=1,unavailable=1))

    def test_album_plays(self):
        self.app.register_blueprint(library_ui.bp)
        other = 'b'*32
        files = library_ui.data['files']
        files[FID].update(id=FID,codec='Opus')
        files[other] = dict(id=other,stamp=[2],codec='FLAC')
        item = dict(id='test',files=list(files.values()))
        with patch.object(library_ui,'albums',{'test':item}), \
             patch('source_selection.Sources.for_files') as sources, \
             patch.object(library_ui.maintenance,'replacement_spec',return_value=None), \
             patch.object(library_ui.maintenance,'opus_reference',return_value=None), \
             patch.object(library_ui.maintenance,'separate_options',return_value=None), \
             patch.object(library_ui.community,'details',return_value={'lb':{'plays':40}}):
            sources.return_value.album_choices.return_value={}
            def counts():
                r=self.client.get('/collection/album/test')
                self.assertTrue(r.cache_control.no_store)
                self.assertEqual(r.json['community'],{'lb':{'plays':40}})
                self.assertNotIn('personalPlays',item)
                return r.json['personalPlays']
            self.assertIsNone(counts())
            self.enable()
            self.enable('jellyfin')
            self.post()
            self.post()
            self.post(data=dict(EVENT,eventId='d'*32,playedMs=1200,reason='skip'))
            with self.app.test_request_context():
                owner=history.privacy.account()
            with history.database() as db:
                db.executemany('INSERT INTO listens VALUES (?,?,?,?,?,?,?,?,?)',
                    [(owner,str(i),other,'[2]',60000,120000,'stop',1,i) for i in range(110)])
            self.assertEqual(counts(),{FID:1,other:110})
            self.user='bob'
            self.assertIsNone(counts())
            self.enable()
            self.assertEqual(counts(),{})
            self.user='alice'
            files[other]['stamp']=[3]
            self.assertEqual(counts(),{FID:1})
            self.enable('history',False)
            self.assertIsNone(counts())

    def test_history_metadata(self):
        self.enable()
        self.post()
        library_ui.data['files'][FID].update(title='Example',trackArtist='Fiction',rel='private')
        info=self.client.get('/api/listens?connections=1').json
        self.assertEqual(info['events'][0]['title'],'Example')
        self.assertNotIn('private',str(info))
        self.assertNotIn('stamp',info['events'][0])
        library_ui.data['files'][FID]['stamp']=[3]
        self.assertNotIn('title',self.get()['events'][0])

    def stats(self):
        return self.client.get('/api/listens?stats=1').json

    def test_stats_owner_consent_and_current_album(self):
        self.assertIsNone(self.stats()['stats'])
        self.enable()
        f = library_ui.data['files'][FID]
        f.update(artist='Duo',trackArtist='Solo',album='Été',genres=[' Pop ','pop','Jazz'],
                 rel='private-path')
        library_ui.data['identities']={FID:dict(albumId='b'*32,variantId='private-id')}
        self.post()
        self.post(data=dict(EVENT,eventId='c'*32,playedMs=1234,reason='skip'))
        self.assertNotIn('stats',self.get())
        event = self.get()['events'][0]
        self.assertEqual((event['album'],event['albumId']),('Été','b'*32))
        result = self.stats()
        self.assertNotIn('private',str(result))
        self.assertEqual(result['stats'],dict(plays=1,playedMs=61234,
            artists=[dict(name='Solo',plays=1)],albums=[dict(name='Duo · Été',plays=1)],
            genres=[dict(name='Jazz',plays=1),dict(name='Pop',plays=1)]))
        self.user='bob'
        self.enable()
        self.assertEqual(self.stats()['stats']['playedMs'],0)
        self.post()
        self.user='alice'
        self.assertEqual(self.stats(),result)
        f.update(stamp=[2],album='private-new')
        stale = self.stats()
        self.assertEqual(stale['stats'],dict(plays=1,playedMs=61234,artists=[],albums=[],genres=[]))
        self.assertNotIn('private',str(stale))
        self.assertNotIn('albumId',stale['events'][0])
        self.assertNotIn('album',stale['events'][0])
        self.enable('history',False)
        self.assertIsNone(self.stats()['stats'])
        self.assertFalse(self.stats()['events'])

    def test_stats_full_history_and_top_ten(self):
        self.enable()
        with self.app.test_request_context():
            owner=history.privacy.account()
        with history.database() as db:
            for i in range(12):
                fid = catalog.key(str(i))
                library_ui.data['files'][fid]=dict(stamp=[1],artist=f'Artist {i:02}',
                    album='Same title',genre=f'Genre {i:02}')
                for j in range(110 if not i else 10):
                    db.execute('INSERT INTO listens VALUES (?,?,?,?,?,?,?,?,?)',
                        (owner,catalog.key(f'{i}-{j}'),fid,'[1]',60000,120000,'ended',1,j))
        result = self.stats()
        self.assertEqual(len(result['events']),100)
        stats = result['stats']
        self.assertEqual((stats['plays'],stats['playedMs']),(220,220*60000))
        for key in ('artists','albums','genres'):
            self.assertEqual(len(stats[key]),10)
            self.assertEqual(stats[key][0]['plays'],110)
        self.assertEqual(stats['albums'][9],dict(name='Artist 09 · Same title',plays=10))

    def test_jellyfin_edition_favorites(self):
        from track_favorites import _matches
        row=dict(itemId='a'*32,duration=120000,recording='slot')
        t=dict(recordingId='rec',releaseTrackId='slot',durationMs=120000)
        ids=dict(MusicBrainzRecording='rec',MusicBrainzTrack='slot')
        for write in (False,True):
            self.assertTrue(_matches(row,t,ids,write))
            self.assertTrue(_matches(row,t,dict(MusicBrainzTrack='slot'),write))
            self.assertFalse(_matches(row,t,dict(ids,MusicBrainzRecording='other'),write))
            self.assertFalse(_matches(dict(row,duration=128000),t,ids,write))
        changed=dict(ids,MusicBrainzTrack='other')
        self.assertTrue(_matches(row,t,changed,False))
        self.assertFalse(_matches(row,t,changed,True))

    @patch('source_selection._readable',return_value=True)
    def test_favorite_list(self,readable):
        files=library_ui.data['files']
        files[FID]=dict(id=FID,root='library',rel='song.opus',codec='Opus',recording='rec',trackid='slot',
            release='edition',artist='Artist',title='Song',disc=1,n=1,seconds=120,stamp=[1])
        def view():
            return self.client.get('/api/listens/favorites').get_json()
        self.assertEqual(view()['tracks'],[])
        self.post('/favorites',dict(ids=[FID],liked=True))
        self.assertEqual(view()['tracks'][0]['files'][0]['id'],FID)
        self.user='bob'
        self.assertEqual(view()['tracks'],[])
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid',serverId='srv')
        self.app.config['PLAYLIST_OWNER_SESSION']=lambda:owner
        row=dict(Type='Audio',Id='d'*32,Path='/music/song.opus',RunTimeTicks=1200000000,UserData=dict(IsFavorite=True),
                 ProviderIds=dict(MusicBrainzTrack='slot',MusicBrainzRecording='rec'))
        with patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'), patch.object(services.jelly_config,'connection',return_value=dict(key='admin',url=owner['url'])), patch.object(services.playlist_session,'_call') as call:
            call.side_effect=[dict(Items=[row],TotalRecordCount=2),dict(Items=[dict(row,Id='b'*32,Path='/music/missing.opus')],TotalRecordCount=2)]
            result=view()
            self.assertEqual((len(result['tracks']),result['excluded']),(1,1))
            self.assertEqual(call.call_args.kwargs['query']['StartIndex'],1)
            self.assertEqual(call.call_args.kwargs['token'],'personal')
            self.assertNotIn('rel',result['tracks'][0]['files'][0])
            row['ProviderIds']['MusicBrainzRecording']='other'
            call.side_effect=[dict(Items=[row]),OSError()]
            result=view()
            self.assertEqual(result['tracks'],[])
            self.assertEqual(result['conflicts'][0]['title'],'Song')
            self.assertEqual(view()['status'],'offline')

    def test_hearts(self):
        archive=catalog.key('archive/song.flac')
        files=library_ui.data['files']
        for fid,root,rel,codec in [(archive,'archive','song.flac','FLAC'),(FID,'library','song.opus','Opus')]:
            files[fid]=dict(id=fid,root=root,rel=rel,codec=codec,recording='rec',release='edition',
                artist='Artist',title='Song',disc=1,n=1,seconds=120,stamp=[1])
        def heart(fid,**body):
            return self.post('/favorites',dict(ids=[fid],**body)).json['favorites'][fid]
        self.assertEqual(heart(archive,liked=True)['status'],'local')
        self.assertTrue(heart(FID)['liked'])
        self.user='bob'
        self.assertFalse(heart(archive)['liked'])
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid',serverId='srv')
        self.app.config['PLAYLIST_OWNER_SESSION']=lambda:owner
        row=dict(Type='Audio',Id='d'*32,Path='/music/song.opus',RunTimeTicks=1200000000,UserData=dict(IsFavorite=True))
        with patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'), \
             patch.object(services.jelly_config,'connection',return_value=dict(key='admin',url=owner['url'])), \
             patch.object(services.community,'get',return_value=None), \
             patch.object(services.playlist_session,'_call') as call:
            call.side_effect=[dict(Items=[row]),dict(Items=[row]),dict(IsFavorite=False),dict(Items=[row]),dict(IsFavorite=True)]
            self.assertTrue(heart(archive)['liked'])
            self.assertEqual(heart(archive,liked=False)['status'],'synced')
            self.assertEqual(call.call_args.kwargs['method'],'DELETE')
            self.assertEqual(call.call_args.args[1],'/UserFavoriteItems/'+row['Id'])
            self.assertEqual(heart(FID,liked=True)['status'],'synced')
            self.assertEqual(call.call_args.kwargs['method'],'POST')
            self.assertEqual(call.call_args.kwargs['token'],'personal')
            call.side_effect=[dict(Items=[row,row]),OSError()]
            self.assertEqual(heart(archive,liked=False)['status'],'pending')
            self.assertFalse(heart(FID)['liked'])
            with patch.dict(files[FID],recording='different'):
                self.assertEqual(heart(archive,liked=True)['status'],'pending')
            self.assertEqual(call.call_count,7)

    def test_archive_listen(self):
        import source_selection
        now=int(services.time.time())
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid')
        row=dict(Id='d'*32,Path='/music/song.opus',RunTimeTicks=1200000000)
        archive=catalog.key('archive/song.flac')
        files=library_ui.data['files']
        def variant(fid,root,rel,codec):
            files[fid]=dict(id=fid,root=root,rel=rel,codec=codec,recording='rec',release='edition',
                            disc=1,n=1,seconds=120,stamp=[1])
        variant(archive,'archive','song.flac','FLAC')
        variant(FID,'library','song.opus','Opus')
        track=dict(TRACK,fileId=archive,recordingId='rec')
        with self.app.test_request_context(),patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'), \
             patch.object(source_selection,'_readable',return_value=True), \
             patch.object(services.jelly_config,'connection',return_value=owner), \
             patch.object(services.community,'get',return_value=services.playlist_profiles.capture([('Audio',row)],owner,now)), \
             patch.object(services.playlist_session,'_call',side_effect=[dict(Items=[row]),{}]) as call:
            self.assertEqual(services.jellyfin(owner,track,now),'sent')
            self.assertEqual(call.call_args.args[1],'/UserPlayedItems/'+row['Id'])
            self.assertEqual(call.call_args.kwargs['method'],'POST')
            for field,bad in [('release','other'),('recording','other'),('seconds',123),('disc',2)]:
                with patch.dict(files[FID],{field:bad}):
                    self.assertEqual(services.jellyfin(owner,track,now),'unavailable')
            variant(catalog.key('library/copy.opus'),'library','copy.opus','Opus')
            self.assertEqual(services.jellyfin(owner,track,now),'unavailable')
            files.pop(FID)
            self.assertEqual(services.jellyfin(owner,track,now),'unavailable')
            self.assertEqual(call.call_count,2)

    def test_report_endpoint(self):
        owner=dict(url='https://invalid.invalid',deviceId='demo',token='test')
        with patch.object(services.playlist_session,'_call') as call:
            for phase in ('start','progress','stop'):
                services.report(owner,'d'*32,EVENT['eventId'],phase,1450,phase=='progress')
            self.assertEqual([x.args[1] for x in call.call_args_list],
                             ['/Sessions/Playing','/Sessions/Playing/Progress','/Sessions/Playing/Stopped'])
            for x in call.call_args_list:
                self.assertEqual(x.kwargs['body']['PositionTicks'],14500000)
                self.assertEqual(x.kwargs['body']['PlaySessionId'],EVENT['eventId'])
                self.assertEqual(x.kwargs['method'],'POST')

    def test_live_delivery(self):
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid',serverId='srv')
        self.app.config['PLAYLIST_OWNER_SESSION']=lambda:owner
        self.enable()
        self.assertEqual(self.enable('live'),409)
        self.enable('jellyfin')
        pulse=dict(EVENT,reason='progress',positionMs=78000)
        with patch.object(services,'resolve',return_value=('d'*32,None)), patch.object(services,'report') as report:
            self.assertEqual(self.post(data=pulse).status_code,204)
            report.assert_not_called()
            self.assertEqual(self.enable('live'),204)
            self.assertTrue(self.get()['live'])
            self.assertTrue(self.post(data=pulse).json['active'])
            self.post(data=dict(pulse,paused=True))
            self.post()
            self.post()
            self.post(data=pulse)
            self.assertEqual([x.args[3] for x in report.call_args_list],['start','progress','stop'])
            self.assertEqual(report.call_args_list[1].args[4:],(78000,True))
            self.assertEqual(self.get()['outbox'],{'reported':1})
            self.post('/flush')
            self.send.assert_not_called()
            pulse['eventId']='b'*32
            self.post(data=pulse)
            report.side_effect=TimeoutError()
            self.post(data=dict(EVENT,eventId='b'*32))
            self.post('/flush')
            self.send.assert_not_called()
            self.assertEqual(self.get()['outbox']['uncertain'],1)
            self.post(data=dict(pulse,eventId='c'*32))
            self.post(data=dict(EVENT,eventId='c'*32))
            self.post('/flush')
            self.assertEqual(self.get()['outbox']['uncertain'],2)
            self.send.assert_not_called()
            self.enable('jellyfin',False)
            self.assertFalse(self.get()['live'])

    def test_fresh_personal_index(self):
        now=int(services.time.time())
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid')
        cfg=dict(url=owner['url'],users={owner['actor']:'Test'},key='admin')
        row=dict(Id='d'*32,Path='/music/song.opus',RunTimeTicks=1200000000,
                 ProviderIds=dict(MusicBrainzTrack='slot',MusicBrainzRecording='rec',MusicBrainzAlbum='edition'))
        item=dict(TRACK,recordingId='rec',releaseTrackId='slot',releaseId='edition')
        cache={}
        with self.app.test_request_context(),patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'), \
             patch.object(services.jelly_config,'connection',return_value=cfg), \
             patch.object(services.community,'get',side_effect=cache.get), \
             patch.object(services.community,'store_many',side_effect=cache.update), \
             patch.object(services.personal,'fetch_for_owner',return_value=[('Audio',row)]) as fetch, \
             patch.object(services.playlist_session,'_call',side_effect=[dict(Items=[row]),{}]+[dict(Items=[row])]*3) as call:
            self.assertEqual(services.jellyfin(owner,item,now),'sent')
            self.assertEqual(call.call_args.args[1],'/UserPlayedItems/'+row['Id'])
            for field in ('recordingId','releaseTrackId','releaseId'):
                self.assertEqual(services.jellyfin(owner,dict(item,**{field:'wrong'}),now),'conflict')
            fetch.assert_called_once_with(owner['actor'],owner,cfg)
            self.assertEqual(call.call_count,5)
            self.assertEqual(len(cache),2)
            self.assertFalse(any('personal' in str(value) for value in cache.values()))

    def test_adapters(self):
        now=int(services.time.time())
        owner=dict(actor='e'*32,token='personal',deviceId='demo',url='https://invalid.invalid')
        row=dict(Id='d'*32,Path='/music/song.opus')
        with self.app.test_request_context(),patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'), \
             patch.object(services.jelly_config,'connection',return_value=owner), \
             patch.object(services.community,'get',return_value=services.playlist_profiles.capture([('Audio',row)],owner,now)), \
             patch.object(services.playlist_session,'_call',side_effect=[dict(Items=[row]),{}]) as call:
            self.assertEqual(services.jellyfin(owner,TRACK,now),'sent')
            self.assertEqual(call.call_args.kwargs['token'],'personal')
            self.assertEqual(call.call_args.kwargs['method'],'POST')


if __name__=='__main__':
    unittest.main()
