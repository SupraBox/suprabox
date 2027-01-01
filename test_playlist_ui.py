"""Private playlist API, no network or production mounts."""
import os
import sys
import time
import tempfile
from pathlib import Path
from unittest.mock import patch, Mock
from types import SimpleNamespace
from werkzeug.exceptions import HTTPException
import session_fixture
import server
import personal
import pipeline
import playlist_ui as ui
import playlist_profiles as src
import community
import library_ui
import catalog

if ui.bp.name not in server.app.blueprints:
    server.app.register_blueprint(ui.bp)
server.password = b'fiction'
auth = ('admin','fiction')
headers = {'X-SupraBox':server.token}
a,b = 'a'*32,'b'*32
ids = [catalog.key('library/'+i) for i in 'xyz']
tracks = [dict(fileId=f, artist=f, title=f, playable=True, familyApproved=True,
               durationMs=100000,features=dict(energy=60,traits=[])) for f in ids]
provider = SimpleNamespace(tracks=lambda **kw:tracks)
with patch('personal_access.account',return_value='account-a') as account, tempfile.TemporaryDirectory() as tmp, patch.object(pipeline,'STATE',Path(tmp)), \
     patch.dict(sys.modules,playlist_catalog=provider), patch.dict(os.environ,JELLYFIN_MUSIC_PATH='/music'), \
     patch.object(src.jelly_config,'connection',return_value=dict(users={a:'A',b:'B'},key='fake',url='fake')):
    community.init()
    client = server.app.test_client()
    other = server.app.test_client()
    base = '/api/playlists'
    def post(path='preview',client=client,**kw):
        account.return_value='account-b' if client is other else 'account-a'
        return client.post(base+'/'+path,json=kw,headers=headers,auth=auth)
    def index(client=client):
        account.return_value='account-b' if client is other else 'account-a'
        return client.get(base,auth=auth).json
    options = dict(name='Route en famille',profileIds=['local'],count=2)
    assert client.get(base).status_code==401
    assert client.post(base+'/preview',auth=auth,json=options).status_code==403
    assert index()['adaptive'] and not index()['intentions']
    assert post('suggestions',profileIds=['local']).json['suggestions']==[dict(name='Route en famille',count=3)]
    assert post('suggestions',profileIds=[a]).status_code==403
    assert post('suggestions',profileIds=[]).status_code==400
    assert index()['localOnly'] and index()['notesEnabled']
    with patch.dict(library_ui.data,files={ids[0]:dict(id=ids[0],stamp=[1])}):
        track,=post('notes',query=ids[0]).json['tracks']
        data=dict(fileId=ids[0],stampKey=track['stampKey'],notes=['classic','family'])
        assert post('notes',**data).status_code==200
        assert post('notes',query=ids[0]).json['tracks'][0]['notes']==data['notes']
        assert not post('notes',other,query=ids[0]).json['tracks'][0]['notes']
        library_ui.data['files'][ids[0]]['stamp']=[2]
        assert post('notes',**data).status_code==409
        assert not post('notes',query=ids[0]).json['tracks'][0]['notes']
    assert post(**dict(options,profileIds=[a])).status_code==403
    assert post(**options,pinned=[ids[0]],excluded=[ids[0]]).status_code==400
    assert post(**options,pinned=[ids[0]],order=[ids[1]]).status_code==400
    for field,bad in (('title',None),('title',123),('title','x'*121),('title','a\nb'),
                      ('description',[]),('description','a\x00b'),('description','x'*1001)):
        assert post(**options,**{field:bad}).status_code==400
    first = post(**options,pinned=[ids[2]],examples=[ids[1]]).json
    assert [r['fileId'] for r in first['tracks']]==[ids[2],ids[1]]
    assert 'Épinglé' in first['tracks'][0]['reasons']
    assert not index()['drafts']
    assert post('save',other,**first).status_code==409
    assert post('save',**dict(first,tracks=[])).json==first
    assert index()['drafts']==[first] and not index(other)['drafts']
    ref = dict(draftId=first['draftId'],revision=first['revision'])
    assert first['title']==options['name'] and first['description']==''
    edited = post(**options,**ref,title='  Mon été  ',description='A\r\nB').json
    assert edited['title']=='Mon été' and edited['description']=='A\nB' and edited['name']==options['name']
    edited_ref = dict(draftId=edited['draftId'],revision=edited['revision'])
    kept = post(**options,**edited_ref).json
    assert kept['title']=='Mon été' and kept['description']=='A\nB'
    assert post(**options,**edited_ref).status_code==409
    reset = post(**options,draftId=kept['draftId'],revision=kept['revision'],title='',description='').json
    assert reset['title']==options['name'] and reset['description']==''
    simulated=post('jellyfin/preview',**ref)
    assert simulated.status_code==200 and simulated.json['localOnly'] and not simulated.json['canApply']
    assert len(simulated.json['matches'])==len(first['tracks'])
    assert post('jellyfin/apply',**ref,confirm=True).status_code==409
    assert post(**options,**ref).json['tracks'][0]['fileId']==ids[2]
    assert post(**options,**ref,excluded=[ids[2]]).status_code==400
    new = post(**options,**ref,pinned=[],excluded=[ids[2]]).json
    assert index()['drafts']==[first]
    assert post('save',**new).json==new
    assert post('save',**ref).status_code==409
    tracks[0]['playable']=False
    hidden=index()
    assert not hidden['drafts'] and hidden['unavailable']==[dict(draftId=new['draftId'],title=new['title'],reason='catalog')]
    assert not index(other)['unavailable']
    account.return_value='account-a'
    tracks[0]['playable']=True
    scope = dict(actor='test',profileIds=[a,b],consents={a:[a,b],b:[a,b]})
    server.app.config['PLAYLIST_ACCESS']=lambda:scope
    options['profileIds']=[a,b]
    assert post(**options).status_code==400
    for uid in (a,b):
        rows = [('MusicAlbum',dict(Id='album',Path='/music/z',UserData=dict(PlayCount=99)))]
        for i,k in enumerate('xyz'):
            rows.append(('Audio',dict(Id=k,Path='/music/'+k,Name=k,AlbumArtist=k,
                         UserData=dict(IsFavorite=i==0 and uid==a,PlayCount=4 if i==1 and uid==b else 0,
                                       Likes=False if i==2 else None))))
        with patch.object(personal,'fetch',return_value=rows), patch('personal_access.owner',return_value=dict(actor=uid)):
            assert client.post('/discover/sync?profile='+uid,json={},auth=auth,headers=headers).status_code==204
    group = post(**options).json
    assert {t['fileId'] for t in group['tracks']}==set(ids[:2])
    assert 'Favori' not in str(group) and 'écouté' not in str(group)
    def read(status,revision=group['revision']):
        with server.app.test_request_context('/api/playlists/jellyfin/preview'):
            try:
                result = ui.load_draft(group['draftId'],revision)
            except HTTPException as error:
                assert error.code==status,(error.code,status)
            else:
                assert status==200
                assert result=={k:group[k] for k in ('name','title','description','profileIds','tracks','warnings')}
    read(404)
    assert post('save',**group).json==group
    read(200)
    read(409,group['revision']+1)
    account.return_value='account-b'
    read(404)
    account.return_value='account-a'
    scope['profileIds']=[a]
    read(403)
    scope['profileIds']=[a,b]
    tracks[0]['playable']=False
    read(409)
    tracks[0]['playable']=True
    scope['rejected']={b:[ids[0]]}
    read(409)
    del scope['rejected']
    scope['consents'].pop(b)
    read(403)
    assert post(**options).status_code==403 and all(d['profileIds']==['local'] for d in index()['drafts'])
    scope['consents'][b]=[a,b]
    solo = post(**dict(options,profileIds=[a])).json
    assert 'Favori' in str(solo)
    assert 'Déjà écouté' in str(post(**dict(options,profileIds=[b])).json)
    assert post('save',**solo).status_code==200
    stale = community.get(personal.prefix(a)+'playlistTracks')
    stale['updated']=time.time()-90000
    read(409)
    assert all(d['profileIds']==['local'] for d in index()['drafts'])
    with patch('personal_access.owner',return_value=dict(actor=a)):
        hidden=index()['unavailable']
        assert any(item.get('profile')==a and item['reason']=='refresh' and item['draftId']==solo['draftId'] for item in hidden)
        assert not any('tracks' in item for item in hidden)
        stale['updated']=time.time()
        assert solo in index()['drafts']
        stale['updated']=time.time()-90000
    audio = Mock(return_value=dict(energy=91,traits=['steady']))
    tracks[0].pop('features')
    with patch.dict(sys.modules,playlist_audio=SimpleNamespace(features=audio,cached_many=lambda records:{})), \
         patch.dict(library_ui.data,files={ids[0]:dict(stamp='s')}), patch.object(catalog,'checked',return_value='fiction'):
        src.analyze([ids[0]])
        assert src.inventory()[0]['energy']==91
        library_ui.data['files'][ids[0]]['stamp']='changed'
        assert src.inventory()[0]['energy'] is None
        audio.assert_called_once()
print('Playlists privées, révisions, consentements, historiques, cache audio OK')
