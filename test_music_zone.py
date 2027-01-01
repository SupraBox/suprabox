"""Private zone creation and renewal with moving ranks, no external services."""
from pathlib import Path
import tempfile
from unittest.mock import patch

import session_fixture
import server
import insights
import playlist_ui as ui
import playlist_dynamic as dynamic
import library_ui
import playlist_profiles
import music_radio

client=server.app.test_client()
auth=('admin','test')
ids=[f'{i:032x}' for i in range(1,31)]
tracks=[dict(fileId=k,artist=k,title=k,energy=60,playable=True,recordingId=k,
             durationMs=180000,traits=set()) for k in ids]
points=[dict(x=(i+.5)/30,y=.5,ids=[fid]) for i,fid in enumerate(ids)]
zone=dict(x0=0,x1=.5,y0=0,y1=1)
def post(path,**data):
    return client.post('/api/'+path,auth=auth,headers={'X-SupraBox':server.token},json=data)

with tempfile.TemporaryDirectory() as tmp, patch.object(ui.pipeline,'STATE',Path(tmp)), \
        patch.object(playlist_profiles,'inventory',return_value=tracks), \
        patch.object(insights,'tempo_rows',return_value=(30,points)), \
        patch.object(music_radio,'get_features',None),patch.object(music_radio,'playback_sources'), \
        patch.object(library_ui,'data',{'files':{k:dict(stamp=[1]) for k in ids}}):
    for bad in [None,{},dict(zone,x0=True),dict(zone,y1=3),dict(zone,x1=0),dict(zone,x0=float('nan'))]:
        for path in ('playlists/zone','music/radio'):
            assert post(path,zone=bad,title='Test').status_code==400
    assert post('playlists/zone',title='Empty',zone=dict(zone,y0=.8)).status_code==422
    assert post('playlists/zone',title=' ',zone=zone).status_code==400
    response=post('playlists/zone',zone=zone,title='Test')
    assert response.status_code==201,response.data
    key=response.json['draftId']
    def selection():
        data=client.get('/api/playlists',auth=auth).json
        job=data['dynamic'][key]
        assert job['days']==7 and not job['remote'] and job['rate']==50
        d=data['drafts'][0]
        assert d['zone']==zone and d['title']=='Test'
        return d['revision'],{r['fileId'] for r in d['tracks']}
    rev,first=selection()
    assert first==set(ids[:15]),first
    a=post('music/radio',zone=zone,count=10).json
    b=post('music/radio',zone=zone,count=10,seen=a['seen']).json
    assert b['exhausted'] and len(b['seen'])==15 and set(b['seen'])==first
    for p in points:
        p['x']=1-p['x']
    assert selection()==(rev,first)
    result=post('playlists/dynamic',action='now',draftId=key,revision=rev)
    assert result.status_code==200,result.data
    assert selection()[1]==set(ids[15:])
print('Zone, invalid requests, radio pagination, private playlist and moving ranks OK')
