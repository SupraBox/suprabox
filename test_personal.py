"""Private test profiles, synthetic audio, no external lookups."""
from pathlib import Path
import tempfile
import os
from unittest.mock import patch
import session_fixture
import server, discovery, personal, community, pipeline as m, library_ui as lib
uid='a'*32
auth=('admin','testing0123456789')
items=[('Audio',dict(AlbumArtist='Artist',Album='Example',Name='Track',Genres=['Rock'],
                     UserData=dict(PlayCount=12,IsFavorite=True,LastPlayedDate='2022-01-01T10:00:00Z')))]
with patch('personal_access.account',return_value='account-a') as account, tempfile.TemporaryDirectory() as tmp:
    for key in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        folder=Path(tmp)/key
        folder.mkdir()
        setattr(m,key,folder)
    os.environ['JELLYFIN_PROFILES']=uid+'=Demo'
    server.app.config['PLAYLIST_OWNER_SESSION']=lambda:dict(actor=uid,token='private',deviceId='demo',url='http://example.invalid')
    community.init()
    server.init()
    server.password=auth[1].encode()
    client=server.app.test_client()
    headers={'X-SupraBox':server.token}
    def post(path,**data):
        return client.post(path+'?profile='+uid,json=data,headers=headers,auth=auth)
    def home():
        return client.get('/discover/home?profile='+uid,auth=auth).json
    assert client.get('/discover/home?profile=other',auth=auth).status_code==404
    assert client.get('/discover/home').status_code==401
    from unittest.mock import Mock
    def page(records,total):
        result=Mock(status_code=200)
        result.json.return_value=dict(Items=records,TotalRecordCount=total)
        return result
    with patch.dict(os.environ,JELLYFIN_URL='http://example.invalid',JELLYFIN_API_KEY='demo'), \
         patch.object(personal.requests.Session,'get',side_effect=[
             page([dict(items[0][1],Id='1')],2),page([dict(items[0][1],Id='2')],2),
             page([],0),page([],0)]) as remote:
        with server.app.test_request_context():
            assert len(list(personal.fetch(uid)))==2
        assert remote.call_args_list[1].kwargs['params']['StartIndex']==1
        assert all(call.kwargs['params']['UserId']==uid and not call.kwargs['allow_redirects']
                   for call in remote.call_args_list)
    with patch.object(personal,'fetch',return_value=items):
        assert post('/discover/sync').status_code==204
    community.store('weekly:listenbrainz:2026-02',dict(provider='ListenBrainz',country='GLOBAL',albums=[dict(gid=None,artist='Artist' if i==1 else 'Unknown',title=str(i),
                                          rank=i,previous=i+10) for i in range(1,15)]))
    brief=client.get('/discover/home?summary=1&profile='+uid,auth=auth).json
    assert brief['artists']==[['Artist',12]] and brief['recent'][0]['title']=='Track'
    assert not client.get('/discover/home?summary=1',auth=auth).json['recent']
    from datetime import date, timedelta
    fresh=dict(kind='Album',title='Fresh',gid='new',date=str(date.today()))
    community.store('disc:sample',dict(new=fresh,old=dict(fresh,gid='old',title='Old',
        date=str(date.today()-timedelta(days=91))),future=dict(fresh,gid='later',title='Soon',
        date=str(date.today()+timedelta(days=1)))))
    with patch.object(discovery,'artists',return_value={'sample':'Artist'}):
        def releases():
            return client.get('/discover/home?summary=1&profile='+uid,auth=auth).json['releases']
        community.store('artist-country:sample','FR')
        assert home()['shelves']['french'][0]['title']=='Fresh'
        community.store('artist-country:sample','CA')
        assert not home()['shelves']['french']
        picks=releases()
        assert [x['title'] for x in picks]==['Fresh']
        post('/discover',action='mark',key=picks[0]['mark'],value='ignored')
        assert not releases()
    h=home()
    assert h['stats']['total']==12 and h['stats']['genres'][0][0]=='Rock'
    assert not client.get('/discover/home',auth=auth).json['stats']
    assert len(h['shelves']['friday'])==10 and h['shelves']['friday']==home()['shelves']['friday']
    row=h['shelves']['because'][0]
    assert 0<row['affinity']<=100
    post('/discover',action='mark',key=row['mark'],value='favorite')
    assert home()['shelves']['saved']
    post('/discover',action='mark',key=row['mark'],value='ignored')
    assert not home()['shelves']['because']
    post('/discover',action='level',value=95)
    assert home()['level']==95
    with patch.object(personal,'fetch',side_effect=ValueError()):
        assert post('/discover/sync').status_code==502
    assert home()['stats']['total']==12
    post('/discover/sync',clear=True)
    assert not home()['stats']
    for typ in ('flac','opus','mp3'):
        p=(m.ARCHIVE if typ=='flac' else m.LIBRARY)/('example.'+typ)
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=duration=2',
               '-metadata','REPLAYGAIN_TRACK_GAIN=-6.0 dB',p])
    lib.refresh()
    assert len(lib.data['files'])==3
    for key in lib.data['files']:
        url='/listen/stream/'+key
        assert client.get(url).status_code==401
        r=client.get(url,auth=auth,headers={'Range':'bytes=0-63'})
        assert r.status_code==206 and len(r.data)==64
        assert client.get('/listen/gain/'+key,auth=auth).json['db']==-6
        signal='/listen/signal/'+key
        assert client.get(signal).status_code==401
        assert client.get(signal+'?mode=bad',auth=auth).status_code==400
        assert client.get(signal,auth=auth).json['db']==0
        data=client.get(signal+'?mode=track',auth=auth).json
        assert data['effective']=='track' and data['db']==-6 and data['rateHz']
        assert client.get(signal+'?mode=album',auth=auth).json['effective']=='off'
        wave='/listen/waveform/'+key
        assert client.get(wave).status_code==401
        peaks=client.get(wave,auth=auth).json['peaks']
        assert 39<=len(peaks)<=42 and 0<max(peaks)<=255
        assert client.get(wave,auth=auth).json['peaks']==peaks
    assert client.get('/listen/waveform/unknown',auth=auth).status_code==403
    assert client.get('/listen/stream/unknown',auth=auth).status_code==403
    assert client.get('/listen/preview/'+uid,auth=auth).status_code==404
    staged=m.STATE/'work'/uid/'opus'
    staged.mkdir(parents=True)
    (staged/'example.opus').write_bytes((m.LIBRARY/'example.opus').read_bytes())
    job=dict(id=uid,status='review',hashes={'example.opus':'demo'})
    server.save(job)
    preview=client.get('/listen/preview/'+uid,auth=auth).json[0]
    stream='/listen/stream/'+preview['id']
    assert client.get(stream,auth=auth).status_code==200
    server.save(job,status='done')
    assert client.get(stream,auth=auth).status_code==404
    assert 'player.js' in client.get('/library',auth=auth,headers={'Accept':'text/html'}).text
    assert 'library.js' in client.get('/library?embedded=1',auth=auth,headers={'Accept':'text/html'}).text
    print('Profils, affinité, sélection hebdomadaire, accès et lecture partielle OK')
