"""Only synthetic local signals and an isolated Flask app."""
import json
import math
import random
from array import array
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

from flask import Flask
from mutagen.flac import FLAC
import catalog
import library_ui as lib
import pipeline as m
import playlist_audio as pa


def signal(name, expression, duration=20):
    path = root/name
    m.run(['ffmpeg','-nostdin','-v','error','-y','-f','lavfi','-i',
           f'aevalsrc={expression}:s=16000:d={duration}',path])
    return path


def pulse(period):
    return f'0.55*sin(2*PI*900*t)*lt(mod(t\\,{period})\\,0.22)'


def record(path):
    return dict(id=path.stem,rel=path.name,root='library',stamp=catalog.stamp(path),codec='FLAC')


def wait():
    deadline = time.monotonic()+10
    while pa.status()['running']:
        assert time.monotonic()<deadline
        time.sleep(.01)
    return client.get(url).json


with tempfile.TemporaryDirectory() as work:
    root = Path(work)
    m.STATE = m.LIBRARY = root
    app = Flask(__name__)
    app.register_blueprint(pa.bp)
    client = app.test_client()
    url = '/api/playlists/audio'
    track = signal('beat.flac',pulse(.5))
    with app.test_request_context(), patch.object(pa,'_measure',side_effect=AssertionError):
        assert pa.features(track)['energy'] is None
    # Percussion masked by a sustained bass. The level-only detector misses it.
    for expected in (78,98,115,128,165,0):
        rng=random.Random(437)
        raw=array('h',(int(15000*math.sin(2*math.pi*120*i/8000)+
                           rng.uniform(-2200,2200)*(expected==0 or (i*expected/480000)%1<.1))
                       for i in range(160000))).tobytes()
        measured=pa._estimate(raw)['bpm']
        assert measured==(expected or None), (expected,measured)
    original = pa.features(track)
    assert original['bpm']==120 and original['traits']==['steady'],original
    assert 0<=original['energy']<=100
    with patch.object(pa,'_measure',side_effect=AssertionError):
        assert pa.features(track)==original
        audio = FLAC(track)
        audio['title']='New tags'
        audio.save()
        assert pa.features(track)==original
    previous = record(track)
    signal('beat.flac',pulse(.625))
    current = record(track)
    assert not pa.cached_many([current])
    changed = pa.features(track)
    assert abs(changed['bpm']-96)<=2,changed
    assert pa.cached_many([current])=={'beat':changed}
    assert pa.features(signal('copy.opus',pulse(.5)))['bpm']==120
    quiet = pa.features(signal('quiet.flac','0.1*'+pulse(.5)))
    assert abs(quiet['energy']-original['energy'])<=2
    tone = pa.features(signal('tone.flac','0.3*sin(2*PI*200*t)'))
    assert tone['bpm'] is None and not tone['traits'] and tone['energy']<original['energy'],tone
    gap = pa.features(signal('gap.flac',pulse(.5)+'*not(between(t\\,7\\,10))'))
    assert gap['traits']==['breaks'],gap
    variable = pa.features(signal('variable.flac','if(lt(t\\,10)\\,'+pulse(.5)+'\\,'+pulse(.625)+')'))
    assert variable['bpm'] is None,variable
    silence = signal('silence.flac','0')
    damaged = root/'invalid.flac'
    damaged.write_bytes(b'bad')
    for path in (silence,signal('short.flac',pulse(.5),3),damaged,root/'absent.flac'):
        value = pa.features(path)
        assert value['energy'] is None and value['bpm'] is None and not value['traits'] and value['reason']
        json.dumps(value,allow_nan=False)
    unstable = signal('unstable.flac',pulse(.75))
    snapshot = record(unstable)
    def replace(path):
        path.write_bytes(b'changed during analysis')
        return original
    with patch.object(pa,'_measure',replace):
        assert pa.features(unstable)['energy'] is None
        assert not pa.cached_many([snapshot])
    with app.test_request_context(), patch.object(pa,'_measure',side_effect=AssertionError):
        assert pa.features(track)==changed
    another = signal('next.flac',pulse(.4))
    records = [current,record(silence),record(another),record(damaged)]
    lib.data = dict(files={r['id']:r for r in records})
    assert client.post(url,json={'action':'start','fileIds':['/etc/passwd']}).status_code==400
    gate = threading.Event()
    entered = threading.Event()
    def blocked(path):
        entered.set()
        assert gate.wait(5)
        return original
    with patch.object(pa,'_measure',blocked):
        assert client.post(url,json={'action':'start','fileIds':['next','beat']}).status_code==202
        assert entered.wait(5)
        assert client.post(url,json={'action':'start'}).status_code==409
        assert client.post(url,json={'action':'cancel'}).status_code==202
        gate.set()
        state = wait()
        assert state['cancelled'] and state['done']==1 and state['total']==2,state
    assert client.post(url,json={'action':'start'}).status_code==202
    state = wait()
    assert state['done']==4 and state['errors']==1 and state['unknown']==1 and state['cached']==3,state
    assert client.get(url+'?pending=1').json['pending']==1
    assert pa.pending()==[record(damaged)]
    assert not pa.complete(dict(energy=60,tempoVersion=1,balance={}))
    assert pa.complete(dict(energy=50,bpm=None,tempoVersion=2,balance={}))
    assert pa.complete(dict(energy=None,bpm=None))
    del lib.data['files'][damaged.stem]
    with patch.object(pa,'_measure',side_effect=AssertionError):
        assert client.post(url,json={'action':'pending'}).status_code==204
    added=record(signal('more.flac',pulse(.6)))
    lib.data['files'][added['id']]=added
    with lib.operations:
        assert client.post(url,json={'action':'pending'}).status_code==202
        assert pa.status()['running'] and pa.status()['total']==1
    assert wait()['errors']==0 and not pa.pending()
    assert pa.start([previous])
    assert wait()['errors']==1
    print('Synthetic tempo, level invariance, breaks, unknowns, cache and background progress OK',original,changed)
