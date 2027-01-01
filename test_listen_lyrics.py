from pathlib import Path
import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from flask import Flask
import catalog
import library_ui as lib
import listen_lyrics as lyrics
import pipeline as m
import playback

app=Flask(__name__)
jid='d'*32
playback.register(app,lambda:[dict(id=jid,status='review',hashes={'a.opus':'fake'})])
client=app.test_client()
key='b'*32
url='/listen/lyrics/'+key
account=None
with tempfile.TemporaryDirectory() as work, patch.dict(sys.modules,accounts=SimpleNamespace(current_user=lambda:account)):
    m.STATE=m.LIBRARY=Path(work)
    track=m.LIBRARY/'song.opus'
    track.write_bytes(b'fake')
    lib.data=dict(files={key:dict(root='library',rel=track.name,stamp=catalog.stamp(track))})
    assert client.get(url).status_code==401
    account=dict(role='user',id='one')
    assert client.get(url+'?path=/fake').status_code==204
    assert client.get(url+'x').status_code==404
    side=track.with_suffix('.lrc')
    side.write_text('\ufeff[ar:test]\n[00:02.03][00:00.1]A\n[00:02.030]B\n[offset:+250]')
    assert client.get(url).json==dict(lines=[dict(ms=0,text='A'),dict(ms=1780,text='A'),dict(ms=1780,text='B')])
    for data in (b'plain',b'\xff',b'[00:01]a'*4097,b'[00:01]a'+b'\n'*lyrics.LIMIT):
        side.write_bytes(data)
        assert client.get(url).status_code==204
    other=m.STATE/'private'
    other.write_text('[00:01]Hidden')
    side.unlink()
    side.symlink_to(other)
    assert client.get(url).status_code==204
    side.unlink()
    os.link(other,side)
    assert client.get(url).status_code==204
    account['role']='admin'
    folder=m.STATE/'work'/jid/'opus'
    folder.mkdir(parents=True)
    (folder/'a.opus').write_bytes(b'fake')
    (folder/'a.lrc').write_text('[offset:-50]\n[01:00]C')
    preview='/listen/lyrics/'+client.get('/listen/preview/'+jid).json[0]['id']
    assert client.get(preview).json==dict(lines=[dict(ms=60050,text='C')])
    account['id']='two'
    assert client.get(preview).status_code==404
    account['role']='user'
    assert client.get(preview).status_code==403

    from mutagen.id3 import ID3, TXXX, USLT
    mp3=m.STATE/'track.mp3'
    tags=ID3()
    tags.add(USLT(encoding=3,text='Texte sans horodatage'))
    tags.save(mp3)
    assert lyrics.response(mp3)[1]==204
    tags.add(TXXX(encoding=3,desc='SYNCEDLYRICS',text=['[00:02.30]Test']))
    tags.save(mp3)
    with app.app_context():
        assert lyrics.response(mp3)[0].json['lines']==[dict(ms=2300,text='Test')]
