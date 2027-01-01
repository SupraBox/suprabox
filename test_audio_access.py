"""Fictional account provider and mock renderer, isolated from the real server."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask
import catalog
import dlna
import library_ui as lib
import pipeline as m
import playback


def call(action,**params):
    return client.post('/listen/dlna',json=dict(action=action,**params))


def discover():
    return call('discover').json['devices'][0]['id']


def media():
    return client.get(ticket,headers={'Range':'bytes=0-3'},environ_overrides={'REMOTE_ADDR':ip})


app = Flask(__name__)
client = app.test_client()
admin = dict(id='one',role='admin',username='same')
other = dict(id='two',role='admin',username='same')
listener = dict(id='three',role='user',username='same')
account = None
jid = 'a'*32
jobs = [dict(id=jid,status='review',hashes={'a.opus':'fake'})]
ip = '192.168.10.8'
receiver = dict(control='http://'+ip+'/control',name='Fake',ip=ip)
playback.register(app,lambda:jobs)


@app.post('/auth/logout')
def logout():
    global account
    account = None
    return '',204


with tempfile.TemporaryDirectory() as work, \
     patch.dict(sys.modules,accounts=SimpleNamespace(current_user=lambda:account)), \
     patch.object(dlna,'base',return_value='http://192.168.10.2'), \
     patch.object(dlna,'search',return_value=[receiver]),patch.object(dlna,'soap',return_value={}) as soap:
    m.STATE = m.LIBRARY = Path(work)
    track=m.LIBRARY/'song.opus'
    m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=1',track])
    lib.data=dict(files={'song':dict(root='library',rel=track.name,stamp=catalog.stamp(track))})
    folder=m.STATE/'work'/jid/'opus'
    folder.mkdir(parents=True)
    (folder/'a.opus').write_bytes(track.read_bytes())
    preview='/listen/preview/'+jid
    assert client.get('/listen/stream/song').status_code==401
    assert call('discover').status_code==401
    assert client.post('/listen/outputs',json=dict(action='discover')).status_code==401
    account=admin
    key=client.get(preview).json[0]['id']
    assert jid not in key
    assert client.get('/listen/stream/'+key).status_code==200
    assert client.get('/listen/stream/'+jid+'-0').status_code==404
    device=discover()
    assert call('load',device=device,key=key).status_code==403
    handle=call('load',device=device,key='song').json['session']
    ticket='/listen/cast/'+dlna.sessions[handle]['ticket']
    assert media().status_code==206
    soap.reset_mock()
    account=listener
    assert client.get(preview).status_code==403
    shared=client.post('/listen/outputs',json=dict(action='discover')).json['devices'][0]
    assert shared['id']!=device and not shared['ip']
    assert client.post('/listen/outputs',json=dict(action='load',device=shared['id'],key=key)).status_code==400
    dlna.revoke_account(listener['id'])
    for op in ('waveform','signal','gain','stream'):
        assert client.get('/listen/'+op+'/'+key).status_code==403
        assert client.head('/listen/'+op+'/'+key).status_code==403
        assert client.get('/listen/'+op+'/song').status_code==200
    for action in ('discover','formats','load','play','pause','seek','stop','status','fallback'):
        assert call(action,device=device,session=handle,role='admin',owner=admin['id']).status_code==403
    account=other
    assert client.get('/listen/stream/'+key).status_code==404
    assert client.get(preview).json[0]['id']!=key
    assert call('formats',device=device).status_code==404
    for action in ('play','pause','status','stop','fallback','seek'):
        assert call(action,session=handle).status_code==404
    second=discover()
    assert device!=second
    assert call('load',device=second,key='song').status_code==409
    soap.assert_not_called()
    account=admin
    assert client.post('/auth/logout').status_code==204
    assert media().status_code==404 and handle not in dlna.sessions
    assert device not in dlna.devices and second in dlna.devices
    account=other
    assert call('load',device=second,key='song').status_code==200
    dlna.revoke_account(other['id'])
    assert not dlna.sessions and not dlna.devices
    print('Playback roles, private preview, DLNA ownership and revocation OK')
