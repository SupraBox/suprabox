"""Integration grants on an isolated installation, with no external service."""
import unittest
from unittest.mock import patch
import service_api
import test_integration_access as fixtures

ADMIN='/admin/service-access'
ROOT='/api/v1/'
TLS='https://localhost'

class ServiceAPI(unittest.TestCase):
    login = fixtures.IntegrationAccess.login

    def setUp(self):
        fixtures.IntegrationAccess.setUp(self)
        self.http_headers={'X-SupraBox':self.csrf}
        token=self.admin.get('/auth/session',base_url=TLS).json['csrf']
        response=self.admin.post('/auth/login',base_url=TLS,headers={'X-SupraBox':token},
                                 json=dict(username='admin',password=fixtures.PASSWORD))
        self.assertEqual(response.status_code,200)
        self.csrf=self.admin.get('/auth/session',base_url=TLS).json['csrf']
        self.headers={'X-SupraBox':self.csrf}
        self.client=fixtures.server.app.test_client()
        self.pending=patch.object(service_api,'_pending',{})
        self.pending.start()
        self.addCleanup(self.pending.stop)

    def issue(self,scope):
        data=dict(action='pair',label='Test',scope=scope)
        response=self.admin.post(ADMIN,json=data,headers=self.headers,base_url=TLS)
        self.assertEqual(response.status_code,200)
        return response.json['code']

    def exchange(self,code):
        return self.client.post(ROOT+'pair',json={'code':code},base_url=TLS)

    def test_personal_hdmi_skip_once(self):
        import ha_player as ha
        from werkzeug.exceptions import Conflict
        session=dict(device=dict(id='speaker',owner='guest'),key='a',ha_next=True)
        live=(('hdmi','handle','guest',('a','b')),0,0,True)
        with patch.object(ha.tv,'_hdmi',return_value=live), patch.dict(ha.dlna.sessions,handle=session):
            for args in [('other','speaker','a'),('guest','other','a'),('guest','speaker','b')]:
                with self.assertRaises(Conflict):
                    ha._skip_hdmi(*args,'next')
            ha._skip_hdmi('guest','speaker','a','next')
            self.assertEqual(session['ha_skip'][0],'next')
            with self.assertRaises(Conflict):
                ha._skip_hdmi('guest','speaker','a','next')

    def test_discover_after_bridge_start(self):
        import ha_player as ha
        with patch.dict(ha._scanned,clear=True), patch.object(ha.dlna,'discovery') as lock, patch.object(
                ha.dlna.relay_core,'with_hdmi',return_value=True), patch.object(
                ha.dlna.relay_core,'connected',side_effect=[False,False,True,True]), patch.object(
                ha.threading,'Thread') as worker:
            for _ in range(4):
                ha.discover('account')
            self.assertEqual(worker.call_count,2)

    def test_personal_player(self):
        import ha_player, browser_remote, shared_session
        def web(**data):
            return self.admin.post('/api/player/browsers',json=data,headers=self.headers,base_url=TLS)
        path=ROOT+'bridge-player'
        code=web(action='haPair').json['code']
        self.assertEqual(self.exchange(code).status_code,403)
        grant=self.client.post(ROOT+'pair',json=dict(code=code,scope='player-account'),base_url=TLS).json
        self.assertEqual(grant['scope'],'player-account')
        self.assertEqual(self.exchange(code).status_code,401)
        hdr={'Authorization':'Bearer '+grant['token']}
        def send(**params):
            return self.client.open(path,method='POST' if params else 'GET',headers=hdr,
                                    json=params or None,base_url=TLS)
        self.assertEqual(self.client.get(ROOT+'albums',headers=hdr,base_url=TLS).status_code,403)
        tab=web(action='share',state='empty',name='Salon').json
        with patch.object(ha_player,'discover'), patch.dict(browser_remote._outputs,
                other=dict(uid='another',command=None,name='Secret',state='playing',until=99999999999)), patch.dict(
                shared_session._rooms,other=dict(owner='other',files=['secret'])):
            info=send().json
            self.assertFalse(info['active'])
            self.assertEqual(web(action='haPalette',accent='red',theme='light').status_code,200)
            self.assertEqual(web(action='haPalette',accent='invalid',theme='light').status_code,400)
            self.assertEqual(send().json['accent'],'red')
            self.assertEqual(send().json['theme'],'light')
            self.assertEqual(send(action='playlistCover',value='other').status_code,409)
            from PIL import Image
            import io
            image=io.BytesIO()
            Image.new('RGB',(16,16),'red').save(image,'JPEG')
            with patch.object(ha_player,'_playlists',return_value=['x','y']),patch.object(
                    ha_player.tv,'_file',return_value=({},None)),patch.object(
                    ha_player.catalog,'cached_thumbnail',return_value=(image.getvalue(),'hash')):
                preview=send(action='playlistCover',value='saved')
                self.assertEqual(preview.mimetype,'image/jpeg')
                self.assertEqual(Image.open(io.BytesIO(preview.data)).size,(232,208))
            self.assertNotIn('Secret',str(info))
            self.assertIn('Web · Salon',info['sources'])
            ref=dict(id=info['id'],revision=info['revision'])
            self.assertEqual(send(action='source',value='Web · Secret',**ref).status_code,409)
            self.assertEqual(send(action='source',value='Web · Salon',**ref).status_code,200)
            self.assertEqual(send(action='playlist',value='other',**ref).status_code,409)
            info=send().json
            ref=dict(id=info['id'],revision=info['revision'])
            self.assertEqual(info['source'],'Web · Salon')
            with patch.object(ha_player,'_playlists',return_value=['a'*32]):
                self.assertEqual(send(action='playlist',value='ok',**ref).status_code,200)
            job=web(action='poll',state='empty',id=tab['id'],lease=tab['lease']).json
            self.assertEqual(job['verb'],'queue')
            self.assertEqual(job['files'],['a'*32])
            browse=dict(action='browse',value='page:0:')
            self.assertEqual(send(**browse).status_code,403)
            self.assertEqual(web(action='haAlbums',key='unknown',enabled=True).status_code,404)
            self.assertEqual(web(action='haAlbums',key=grant['id'],enabled=True).status_code,200)
            track=dict(id='b'*32,disc=1,n=1,editionId='main',occurrenceId='one',
                       codec='FLAC',root='archive',title='Rivage',seconds=193)
            card=dict(id='abc',album='Sable',artist='Mer',referenceEditionId='main',
                      files=[track,dict(track,id='c'*32,codec='Opus'),dict(track,id='d'*32,editionId='other')])
            cards={i:dict(card,id=str(i)) for i in range(25)}
            with patch.object(ha_player.library_ui,'albums',cards), patch.object(
                    ha_player.library_ui,'data',dict(time=100,files={track['id']:track})), patch.object(
                    ha_player.library_ui,'state',{}):
                page=send(**browse).json
                self.assertEqual(len(page['items']),24)
                self.assertEqual(len(send(action='browse',value=page['more']).json['items']),1)
                self.assertEqual(send(action='browse',value='page:0:Vide').json['items'],[])
                album=page['items'][0]['id']
                self.assertEqual(send(action='browse',value=album).json['tracks'],
                                 [dict(title='Rivage',duration=193)])
                with patch.object(ha_player,'_web_command') as start:
                    self.assertEqual(send(action='album',value=album,**ref).status_code,200)
                    self.assertEqual(start.call_args.args[2],[track['id']])
                player=fixtures.server.app.extensions['dlna_queue']
                queue=dict(owner=browser_remote._outputs[tab['id']]['uid'],device='bridge',
                           keys=['a'*32],id='active',revision=7,index=0,state='playing',position=4,duration=120)
                with patch.object(player,'current',queue), patch.object(player,'dispatch') as dispatch:
                    # An unavailable HDMI session must not fall back to the previously selected browser.
                    self.assertIsNone(send().json['source'])
                    outputs={'HDMI · Salon':('bridge',{'receiver':'0'*32,'name':'Salon'})}
                    with patch.object(ha_player,'_outputs',return_value=outputs), patch.object(
                            ha_player.tv,'_hdmi',return_value=None):
                        info=send().json
                        active=dict(id=info['id'],revision=info['revision'])
                        def album_at(index):
                            return send(action='albumAt',value=dict(album=album,index=index),**active)
                        self.assertEqual(album_at(1).status_code,409)
                        dispatch.assert_not_called()
                        self.assertEqual(send(action='album',value=album,**active).status_code,200)
                        self.assertTrue(dispatch.call_args.kwargs['personal'])
                        self.assertEqual(dispatch.call_args.kwargs['replace'],('active',7))
                        self.assertEqual(dispatch.call_args.args[1]['device'],'bridge')
                        self.assertEqual(album_at(0).status_code,200)
                        with patch.object(ha_player,'_playlists',return_value=['a'*32,'b'*32]):
                            reply=send(action='playlistAt',value=dict(playlist='ok',index=1),**active)
                            self.assertEqual(reply.status_code,200)
                            self.assertEqual(dispatch.call_args.kwargs['start_index'],1)
                device=web(action='arrive').json
                frame=dict(active=True,local=False,owner=None,revision='live.7',files=['a'*32],
                           receiver=dict(id='bridge'),index=0,position=8000,playing=True,name='Salon')
                with patch.object(player,'mirror',side_effect=lambda uid:dict(frame)), patch.object(
                        player,'mirror_command',return_value={}) as command:
                    pulse=web(action='presence',shared=True,name='Mac',**device).json['room']
                    self.assertNotIn('files',pulse)
                    self.assertEqual(pulse['receiver']['id'],'bridge')
                    params=dict(device,shared=True,revision=pulse['revision'])
                    with patch('session_catalog.resolve',return_value=[]) as resolve:
                        self.assertEqual(web(action='sessionTracks',**params).status_code,200)
                        resolve.assert_called_once_with(frame['files'])
                    self.assertEqual(web(action='sessionCommand',verb='toggle',**params).status_code,200)
                    command.assert_called_once()
                    params['revision']='old.6'
                    self.assertEqual(web(action='sessionCommand',verb='stop',**params).status_code,409)
                    command.assert_called_once()
                self.assertEqual(web(action='haAlbums',key=grant['id'],enabled=False).status_code,200)
                self.assertEqual(send(action='albumCover',value=album).status_code,403)
                self.assertEqual(send(action='album',value=album,**ref).status_code,403)
            # A paused local browser must not capture a playlist addressed to HDMI.
            room=dict(revision='paused',stamp=0,files=['a'*32]*20,index=19,playing=False,position=0)
            player=fixtures.server.app.extensions['dlna_queue']
            with patch.object(ha_player,'_room',return_value=room), patch.object(
                    ha_player,'_outputs',return_value={'HDMI · Salon':('hdmi',{'name':'Salon'})}), patch.object(
                    ha_player,'_playlists',return_value=['a'*32]), patch.object(player,'dispatch') as dispatch:
                with patch.dict(ha_player._selected,{},clear=True):
                    info=send().json
                    self.assertEqual(info['source'],'HDMI · Salon')
                    self.assertEqual(len(info['queue']),20)
                    ref=dict(id=info['id'],revision=info['revision'])
                    room['files'][19]='b'*32
                    self.assertNotEqual(info['artId'],send().json['artId'])
                    self.assertEqual(send(action='cover',value=info['artId'],**ref).status_code,409)
                    self.assertEqual(send(action='playlist',value='ok',**ref).status_code,200)
                    self.assertEqual(dispatch.call_args.args[1]['device'],'hdmi')
                    with patch.object(ha_player,'_room_command') as command:
                        self.assertEqual(send(action='play',**ref).status_code,200)
                        self.assertEqual(command.call_args.args[2],'destination')
                    with patch.object(ha_player,'_outputs',return_value={'HDMI · Salon':('hdmi',{'receiver':'0'*32})}):
                        room['outputId']='hdmi'
                        with patch.object(ha_player.tv,'_hdmi',return_value=None):
                            lost=send().json
                            self.assertFalse(lost['active'])
                            self.assertNotIn('title',lost)
                        room.pop('outputId')
                    room['playing']=True
                    self.assertIsNone(send().json['source'])
            self.assertEqual(web(action='haRevoke',key=grant['id']).status_code,200)
            self.assertEqual(send().status_code,401)

    def test_first_playlist_uses_displayed_hdmi_without_selector_change(self):
        import ha_player, browser_remote, shared_session
        def web(**data):
            return self.admin.post('/api/player/browsers',json=data,headers=self.headers,base_url=TLS)
        code=web(action='haPair').json['code']
        grant=self.client.post(ROOT+'pair',json=dict(code=code,scope='player-account'),base_url=TLS).json
        def send(**params):
            return self.client.open(ROOT+'bridge-player',method='POST' if params else 'GET',
                headers={'Authorization':'Bearer '+grant['token']},json=params or None,base_url=TLS)
        src=web(action='arrive').json
        def pulse(**kwargs):
            return web(action='presence',shared=True,boundOutput=True,name='PC',**src,
                version='c'*32,index=0,position=12000,files=['d'*32],**kwargs).json['room']
        player=fixtures.server.app.extensions['dlna_queue']
        outputs={'HDMI · Salon':('bridge',dict(receiver='0'*32,name='Salon'))}
        with patch.dict(ha_player._selected,{},clear=True),patch.dict(shared_session._rooms,{},clear=True),patch.object(
                ha_player,'_outputs',return_value=outputs),patch.object(
                ha_player,'_playlists',return_value=['a'*32]),patch.object(
                player,'dispatch') as dispatch,patch.object(ha_player,'_web_command') as pc:
            for proof in ({}, {'webId':'fake','webLease':'fake'}):
                self.assertTrue(pulse(**proof)['local'])
                info=send().json
                self.assertFalse(info['active'])
                self.assertEqual(info['source'],'HDMI · Salon')
                ref=dict(id=info['id'],revision=info['revision'])
                self.assertEqual(send(action='playlist',value='ok',**ref).status_code,200)
                self.assertEqual(dispatch.call_args.args[1],dict(action='start',keys=['a'*32],device='bridge'))
                self.assertEqual(send(action='next',**ref).status_code,409)
                self.assertFalse(pulse()['commands'])
                pc.assert_not_called()
            outputs.clear()
            self.assertEqual(send(action='playlist',value='ok',**ref).status_code,409)
            self.assertFalse(pulse()['commands'])
            pc.assert_not_called()

    def test_scopes_and_revocation(self):
        data=dict(action='pair',label='Test',scope='stats')
        self.assertEqual(self.admin.post(ADMIN,json=data,headers=self.http_headers).status_code,403)
        self.assertEqual(self.admin.post(ADMIN,json=data,base_url=TLS).status_code,403)
        code=self.issue('stats')
        self.assertNotIn(code,self.admin.get(ADMIN).text)
        self.assertEqual(self.client.post(ROOT+'pair',json={'code':code}).status_code,403)
        grant=self.exchange(code).json
        self.assertEqual(self.exchange(code).status_code,401)
        token=grant['token']
        self.assertNotIn(token,(self.root/service_api.FILE).read_text())
        self.assertNotIn(token,self.admin.get(ADMIN).text)
        hdr={'Authorization':'Bearer '+token}
        self.assertEqual(self.client.get(ROOT+'status',headers=hdr,base_url=TLS).status_code,200)
        self.assertEqual(self.client.get(ROOT+'status',headers=hdr).status_code,403)
        self.assertEqual(self.client.get(ROOT+'albums',headers=hdr,base_url=TLS).status_code,403)
        self.assertEqual(self.admin.get(ROOT+'status',base_url=TLS).status_code,401)
        for path in (ADMIN,'/collection','/listen/stream/'+32*'a'):
            self.assertEqual(self.client.get(path,headers=hdr,base_url=TLS).status_code,401)
        self.assertEqual(self.admin.post(ADMIN,base_url=TLS,headers=self.headers,json=dict(action='revoke',id=grant['id'])).status_code,204)
        self.assertEqual(self.client.get(ROOT+'status',headers=hdr,base_url=TLS).status_code,401)

    def test_key_lifetime_and_usage(self):
        def manage(**data):
            return self.admin.post(ADMIN,json=data,headers=self.headers,base_url=TLS)
        def pair(days):
            return manage(action='pair',label='Test',scope='stats',days=days)
        for days in (0,-1,366,True,'7',1.5,None):
            self.assertEqual(pair(days).status_code,400)
        grant=self.exchange(pair(7).json['code']).json
        self.assertIsNone(grant['lastUsed'])
        hdr={'Authorization':'Bearer '+grant['token']}
        def current():
            return self.admin.get(ADMIN,base_url=TLS).json['grants'][0]
        self.assertEqual(self.client.get(ROOT+'albums',headers=hdr,base_url=TLS).status_code,403)
        self.assertIsNone(current()['lastUsed'])
        with patch.object(service_api,'_save',wraps=service_api._save) as save:
            for _ in range(3):
                self.assertEqual(self.client.get(ROOT+'status',headers=hdr,base_url=TLS).status_code,200)
            self.assertEqual(save.call_count,1)
        self.assertTrue(current()['lastUsed'])
        self.assertEqual(manage(action='renew',id=grant['id'],days=1).status_code,400)
        renewed=manage(action='renew',id=grant['id'],days=365,scope='catalog').json
        self.assertEqual(renewed['scope'],'stats')
        self.assertNotIn('token',renewed)
        self.assertGreaterEqual(renewed['expires']-grant['expires'],358*service_api.DAY)
        self.assertEqual(self.client.get(ROOT+'status',headers=hdr,base_url=TLS).status_code,200)
        with patch.object(service_api,'time') as clock:
            clock.time.return_value=renewed['expires']
            self.assertEqual(self.client.get(ROOT+'status',headers=hdr,base_url=TLS).status_code,401)
            self.assertEqual(manage(action='renew',id=grant['id'],days=90).status_code,404)
        self.assertEqual(manage(action='revoke',id=grant['id']).status_code,204)
        self.assertEqual(manage(action='renew',id=grant['id'],days=90).status_code,404)

    def test_catalog(self):
        token=self.exchange(self.issue('catalog')).json['token']
        def page(query=''):
            return self.client.get(ROOT+'albums'+query,headers={'Authorization':'Bearer '+token},base_url=TLS)
        albums={i:dict(id=str(i),albumId='stable-'+str(i),artist='A',album='B',files=['private-path']) for i in range(101)}
        with patch.multiple(service_api.library_ui,albums=albums,state={'revision':1},data=dict(time=123,files={})):
            first=page()
            self.assertNotIn('private-path',first.text)
            self.assertEqual(first.json['items'][0]['id'],'stable-0')
            self.assertEqual(first.json['nextOffset'],100)
            query='?offset=100&revision='+first.json['revision']
            self.assertEqual(len(page(query).json['items']),1)
            service_api.library_ui.state['revision']=2
            self.assertEqual(page(query).status_code,409)
            service_api.library_ui.data['partial']=True
            self.assertEqual(page().status_code,503)

    def test_hdmi_player(self):
        import dlna, relay_core, system_updates, time
        endpoint=ROOT+'bridge-player'
        agent,_=system_updates.register_agent('Salon','1.4.4-alpha.3',['dlna-relay'],owner='local-admin')
        stats=self.exchange(self.issue('stats')).json
        def auth(grant):
            return {'Authorization':'Bearer '+grant['token']}
        self.assertEqual(self.client.get(endpoint,base_url=TLS,headers=auth(stats)).status_code,403)
        code=self.issue('bridge-player')
        self.assertEqual(self.exchange(code).status_code,403)
        grant=self.client.post(ROOT+'pair',json=dict(code=code,scope='bridge-player'),base_url=TLS).json
        self.assertEqual(grant['bridge'],agent)
        self.assertEqual(self.client.get(ROOT+'albums',base_url=TLS,headers=auth(grant)).status_code,403)
        def command(action=None,rev=1):
            if action is None:
                return self.client.get(endpoint,base_url=TLS,headers=auth(grant))
            return self.client.post(endpoint,json=dict(action=action,id='mix',revision=rev),base_url=TLS,headers=auth(grant))
        player=fixtures.server.app.extensions['dlna_queue']
        device=dict(id='dev',owner='local-admin',relay=agent,receiver='0'*32)
        session=dict(device=device,until=time.monotonic()+300)
        q=dict(id='mix',revision=1,owner='local-admin',name='Salon',device='dev',handle='test',keys=['private-key'],
               index=0,position=10,duration=120,state='playing',output='FLAC',allowed=lambda *a:True)
        with patch.object(relay_core,'_peer',(agent,'local',time.monotonic())), patch.object(
                relay_core,'accepts_bridge',return_value=True), patch.object(player,'current',q), patch.dict(
                dlna.sessions,test=session),patch.object(player,'_call',return_value={}) as dispatched:
            self.assertTrue(command().json['active'])
            self.assertNotIn('private-key',command().text)
            self.assertEqual(command('start').status_code,400)
            self.assertEqual(command('pause',0).status_code,409)
            device['receiver']='1'*32
            self.assertEqual(command('pause').status_code,403)
            dispatched.assert_not_called()
            device['receiver']='0'*32
            self.assertEqual(command('pause').json['state'],'paused')
            self.assertEqual(command('play',2).json['state'],'playing')
            self.assertEqual(dispatched.call_count,2)
            self.admin.post(ADMIN,json=dict(action='revoke',id=grant['id']),headers=self.headers,base_url=TLS)
            self.assertEqual(command('stop',3).status_code,401)

    def test_shared_hdmi(self):
        import dlna, relay_core, system_updates, time, browser_remote
        agent,_=system_updates.register_agent('Salon','1.4.4-alpha.3',['dlna-relay'],owner='local-admin')
        code=self.issue('bridge-shared')
        self.assertEqual(self.exchange(code).status_code,403)
        grant=self.client.post(ROOT+'pair',json=dict(code=code,scope='bridge-shared'),base_url=TLS).json
        headers={'Authorization':'Bearer '+grant['token']}
        self.assertEqual(grant['days'],90)
        renewal=dict(action='renew',id=grant['id'],days=180)
        with patch.object(service_api,'_bridge',return_value='another-bridge'):
            self.assertEqual(self.admin.post(ADMIN,json=renewal,headers=self.headers,base_url=TLS).status_code,403)
        updated=self.admin.post(ADMIN,json=renewal,headers=self.headers,base_url=TLS).json
        self.assertEqual(updated['scope'],'bridge-shared')
        self.assertEqual(updated['days'],180)
        def send(**params):
            return self.client.open(ROOT+'bridge-player',method='POST' if params else 'GET',
                                    base_url=TLS,headers=headers,json=params or None)
        dev=dict(id='speaker',owner='guest',relay=agent,receiver='0'*32,batchVolume=True,rendering=True)
        s=dict(device=dev,until=time.monotonic()+300,key='private',duration=145,display_sid='guest-cookie',
               projection=(time.monotonic(),21000,True),ha_next=True)
        with patch.object(relay_core,'_peer',(agent,'local',time.monotonic())), patch.object(
                relay_core,'accepts_bridge',return_value=True), patch.dict(dlna.sessions,session=s), patch.object(
                browser_remote,'_sessions',return_value={'guest-cookie'}), patch.object(
                dlna,'sound',return_value=dict(volume=28,mute=False)) as sound, patch(
                'display_state.cover',return_value=b'jpeg'):
            info=send().json
            self.assertTrue(info['active'])
            # The first response does not wait for a CEC round trip.
            for _ in range(50):
                if 'volume' in info:
                    break
                time.sleep(.01)
                info=send().json
            with patch('ha_player.wave',return_value=[12,21]) as wave:
                self.assertEqual(send().json['waveform'],[12,21])
                wave.assert_called_once_with('private','guest')
            self.assertEqual(info['volume'],28)
            self.assertEqual(int(info['time']),21)
            self.assertNotIn('private',str(info))
            ref=dict(id=info['id'],revision=info['revision'])
            self.assertEqual(send(action='cover',**ref).data,b'jpeg')
            self.assertEqual(send(action='volume_up',**ref).status_code,200)
            sound.assert_called_with(dev,dict(action='volume',value='1'))
            self.assertEqual(send(action='next',**ref).status_code,200)
            self.assertEqual(send(action='next',**ref).status_code,409)
            dev['receiver']='1'*32
            self.assertFalse(send().json['active'])
            self.assertEqual(send(action='mute',**ref).status_code,409)
            dev['receiver']='0'*32
            s['display_sid']='expired'
            self.assertFalse(send().json['active'])

    def test_expiry(self):
        code=self.issue('catalog')
        next(iter(service_api._pending.values()))['expires']=0
        self.assertEqual(self.exchange(code).status_code,401)

if __name__=='__main__':
    unittest.main()
