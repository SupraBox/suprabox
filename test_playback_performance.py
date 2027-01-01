"""Local Flask requests with synthetic media. No user state or LAN."""
from pathlib import Path
import os
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask
import catalog
import library_ui as lib
import performance
import pipeline as m
import playback

app=Flask(__name__)
app.testing=True
performance.install(app)
jid='b'*32
jobs=Mock(return_value=[dict(id=jid,status='review',hashes={'preview.opus':'fake'})])
playback.register(app,jobs)
client=app.test_client()
account=dict(id='listener-one',role='user')
key='a'*32
wave='/listen/waveform/'+key

with tempfile.TemporaryDirectory() as work, patch.dict(sys.modules,accounts=SimpleNamespace(current_user=lambda:account)):
    m.STATE=m.LIBRARY=Path(work)
    track=m.LIBRARY/'fiction.opus'
    m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=d=2',track])
    entry=dict(root='library',rel=track.name,stamp=catalog.stamp(track))
    lib.data=dict(files={key:entry})
    with patch.object(playback,'waveform',wraps=playback.waveform) as decode:
        start=time.perf_counter()
        first=client.get(wave)
        cold=time.perf_counter()-start
        assert first.status_code==200 and max(first.json['peaks'])>0
        assert first.cache_control.no_store
        with playback._wave_worker:
            start=time.perf_counter()
            assert client.get(wave).json==first.json
            hot=time.perf_counter()-start
            account['id']='listener-two'
            busy=client.get(wave)
            assert busy.status_code==503 and busy.headers['Retry-After']=='2'
            with client.get('/listen/stream/'+key,headers={'Range':'bytes=1-9'}) as part:
                assert part.status_code==206 and part.data==track.read_bytes()[1:10]
        assert client.get(wave).json==first.json and decode.call_count==2
        account['id']='listener-one'
        before=track.stat()
        copy=track.with_suffix('.tmp')
        copy.write_bytes(track.read_bytes())
        os.utime(copy,ns=(before.st_atime_ns,before.st_mtime_ns))
        copy.replace(track)
        assert client.get(wave).status_code==409
        entry['stamp']=catalog.stamp(track)
        assert client.get(wave).status_code==200 and decode.call_count==3
        account['role']='invalid'
        assert client.get(wave).status_code==403
        account=None
        assert client.get(wave).status_code==401
        account=dict(id='listener-one',role='admin')
        for op in ('signal','gain','lyrics'):
            assert client.get('/listen/'+op+'/'+key).status_code in (200,204)
        folder=m.STATE/'work'/jid/'opus'
        folder.mkdir(parents=True)
        (folder/'preview.opus').write_bytes(track.read_bytes())
        preview=client.get('/listen/preview/'+jid).json[0]['id']
        jobs.reset_mock()
        assert client.get('/listen/waveform/'+preview).status_code==200
        jobs.assert_called_once()
        account['id']='listener-two'
        assert client.get('/listen/waveform/'+preview).status_code==404
        assert decode.call_count==4
    stats=performance.snapshot()
    assert all(value not in str(stats) for value in (work,key,jid,preview,'listener-one','fiction.opus'))
    routes={r['route']:r for r in stats['routes']}
    for operation in ('stream','gain','lyrics','signal','waveform'):
        assert 'disk' in routes['GET /listen/'+operation+'/<key>']['parts']
    assert 'sqlite' in routes['GET /listen/waveform/<key>']['parts']
    cache=next(c for c in stats['caches'] if c['label']=='Formes d’onde')
    assert (cache['hits'],cache['misses'])==(1,5),cache
    # A source changed during analysis must never populate the cache.
    account['id']='listener-three'
    def replace_during_decode(path):
        path.write_bytes(path.read_bytes()+b'x')
        return [255]
    with patch.object(playback,'waveform',side_effect=replace_during_decode):
        assert client.get(wave).status_code==409
    entry['stamp']=catalog.stamp(track)
    with patch.object(playback,'waveform',side_effect=OSError):
        assert client.get(wave).status_code==204
    with patch.object(playback,'waveform',return_value=[12]), patch.object(playback,'_WAVE_LIMIT',1):
        playback._waves.clear()
        for uid in ('three','four','three'):
            account['id']=uid
            assert client.get(wave).json=={'peaks':[12]}
            assert len(playback._waves)==1
    print(f'Waveform cold {1000*cold:.2f} ms, cached while busy {1000*hot:.2f} ms. Access and timings OK.')
