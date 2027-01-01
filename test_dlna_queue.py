"""Real Flask authentication and server thread, fake renderer, synthetic audio."""
import os
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from werkzeug.exceptions import Forbidden

import session_fixture
import accounts
import catalog
import dlna
import dlna_queue
import library_ui
import pipeline as m
import server

path = dlna_queue.URL
client = server.app.test_client()
auth = ('admin','fixture')
headers = {'X-SupraBox':server.token}
keys = ['a'*32,'b'*32,'c'*32]
player = server.app.extensions['dlna_queue']
changed = threading.Event()
uris = []
state = 'PLAYING'


def soap(device,action,**args):
    global state
    if action=='SetAVTransportURI':
        uris.append(args['CurrentURI'])
        state='PLAYING'
        if len(uris)==1:
            raise dlna.FormatError('MP3 only')
        if len(uris)==3:
            changed.set()
    if action=='GetTransportInfo':
        if state=='lost':
            raise OSError('fixture')
        return dict(CurrentTransportState=state)
    if action=='GetPositionInfo':
        return dict(RelTime='00:00:02', TrackDuration='00:00:03')
    if action in ('Play','Pause','Stop'):
        state={'Play':'PLAYING','Pause':'PAUSED_PLAYBACK','Stop':'STOPPED'}[action]
    return {}


def send(action, **kw):
    return client.post(path,auth=auth,headers=headers,json=dict(action=action,**kw))


def wait(until):
    limit=time.monotonic()+3
    while not until():
        assert time.monotonic()<limit
        time.sleep(.01)


def run():
    global state
    assert client.get(path).status_code==401
    assert client.post(path,auth=auth,json={}).status_code==403
    assert client.get(path,auth=auth).json=={'active':False}
    owner='local-admin'
    target=dict(ip='192.168.10.8',name='Salon',control='http://192.168.10.8/control',
                id='fixture',owner=owner,until=time.monotonic()+90)
    dlna.devices['fixture']=target
    dlna.devices['foreign']=dict(target,id='foreign',owner='other')
    assert send('start',device='foreign',keys=keys).status_code==404
    assert send('start',device='fixture',keys=[keys[0]+'-0']).status_code==400
    assert send('start',device='fixture',keys=[]).status_code==400
    try:
        player.dispatch(owner,dict(action='start',device='fixture',keys=keys),
                        allowed=lambda device,key:key==keys[0])
    except Forbidden:
        assert not uris and player.current is None
    else:
        raise AssertionError('Partial grant accepted')
    result=send('start',device='fixture',keys=keys)
    assert result.status_code==200,result.data
    first=result.json
    assert player.mirror(owner) is None
    assert first['index']==0 and 'MP3' in first['output']
    assert [uri.rsplit('.',1)[1] for uri in uris]==['opus','mp3']
    assert not {'ticket','session','uri','owner'} & first.keys()
    # No HTTP request drives the next track.
    wait(lambda: player.current['seen'])
    state='STOPPED'
    assert changed.wait(3)
    current=client.get(path,auth=auth).json
    assert current['index']==1 and current['key']==keys[1]
    assert send('next',id=first['id'],revision=first['revision']).status_code==409
    assert send('start',device='fixture',keys=keys).status_code==409
    assert player.dispatch('other',dict(action='status'),allowed=lambda *_:True)=={'active':False}
    assert client.post('/listen/dlna',auth=auth,headers=headers,
                       json=dict(action='load',device='fixture',key=keys[0])).status_code==409
    for action in ('pause','play','seek','previous','next'):
        response=send(action,id=current['id'],revision=current['revision'],**({'time':1} if action=='seek' else {}))
        assert response.status_code==200,response.data
        current=response.json
    for bad in (-1,len(keys),True):
        assert send('jump',index=bad,id=current['id'],revision=current['revision']).status_code==400
    current=send('jump',index=0,id=current['id'],revision=current['revision']).json
    assert current['index']==0 and current['count']==len(keys)
    from werkzeug.exceptions import Conflict
    replacement=dict(action='start',device='fixture',keys=list(reversed(keys)))
    with server.app.test_request_context():
        try:
            player.dispatch(owner,replacement,allowed=lambda *_:True,start_index=1,replace=(current['id'],0))
        except Conflict:
            assert player.current['id']==current['id']
        else:
            raise AssertionError('stale replacement')
        current=player.dispatch(owner,replacement,allowed=lambda *_:True,start_index=1,personal=True,
                                replace=(current['id'],current['revision']))
        assert current['index']==1 and current['key']==keys[-2] and current['count']==len(keys)
    frame=player.mirror(owner)
    assert frame['index']==1 and frame['files']==replacement['keys']
    assert frame['receiver']['id']=='fixture' and player.mirror('other') is None
    count=len(uris)
    player.mirror_command(owner,frame,dict(verb='jump',arg=0))
    assert len(uris)==count+1 and player.mirror(owner)['index']==0
    try:
        player.mirror_command(owner,frame,dict(verb='stop'))
    except Conflict:
        assert player.current is not None
    else:
        raise AssertionError('stale web command')
    player.mirror_command(owner,player.mirror(owner),dict(verb='toggle'))
    assert state=='PAUSED_PLAYBACK'
    player.mirror_command(owner,player.mirror(owner),dict(verb='seek',arg=1000))
    dlna.devices['second']=dict(target,id='second',name='Cuisine',control='http://192.168.10.8/second')
    before=dict(player.current)
    try:
        player.transfer(owner,before,'second',lambda *_:False)
    except Forbidden:
        assert player.current['device']=='fixture'
    else:
        raise AssertionError('unauthorized transfer')
    player.transfer(owner,before,'second',lambda d,k:d=='second' and k in keys)
    current=client.get(path,auth=auth).json
    assert current['device']=='second' and current['index']==before['index']
    assert current['revision']==before['revision']+1
    assert send('stop',id=current['id'],revision=current['revision']).json=={'active':False}
    assert not dlna.sessions
    assert send('start',device='fixture',keys=keys).status_code==200
    count=len(uris)
    state='lost'
    wait(lambda: player.current is None)
    assert not dlna.sessions and len(uris)==count
    assert send('start',device='fixture',keys=keys).status_code==200
    ticket='/listen/cast/'+dlna.sessions[player.current['handle']]['ticket']
    receiver={'REMOTE_ADDR':target['ip']}
    with client.get(ticket,headers={'Range':'bytes=0-3'},environ_overrides=receiver) as response:
        assert response.status_code==206 and response.data==b'OggS'
    with accounts._db(True) as db:
        db.execute('DELETE FROM sessions')
    assert client.get(ticket,environ_overrides=receiver).status_code==404
    wait(lambda: player.current is None)
    assert not dlna.sessions


with tempfile.TemporaryDirectory() as tmp, patch.object(m,'LIBRARY',Path(tmp)), \
        patch.dict(os.environ,DLNA_BASE_URL='http://192.168.10.2:8788'), \
        patch.object(dlna_queue,'INTERVAL',.04),patch.object(dlna,'soap',side_effect=soap):
    track=Path(tmp)/'demo.opus'
    m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=duration=3',track])
    library_ui.data={'files':{key:dict(root='library',rel=track.name,stamp=catalog.stamp(track)) for key in keys}}
    run()
print('DLNA autonomous queue, fallback, playback without polling clients, revision, isolation and revocation OK')
