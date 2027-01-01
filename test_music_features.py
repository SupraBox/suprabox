import tempfile
import time
from pathlib import Path
from unittest.mock import patch
import acoustic
import catalog
import library_ui as lib
import music_features as features
import pipeline as m
import playlist_audio as pa

with tempfile.TemporaryDirectory() as tmp:
    m.STATE=m.LIBRARY=Path(tmp).resolve()
    p=m.LIBRARY/'sample.flac'
    m.run(['ffmpeg','-v','error','-f','lavfi','-i',
           r'aevalsrc=0.55*sin(2*PI*900*t)*lt(mod(t\,0.5)\,0.22):s=16000:d=20',p])
    f=catalog.read(p,'library',p.name,catalog.stamp(p))
    f['fp']=acoustic.identity(p,'FLAC')
    fid=f['id']
    lib.data=dict(files={fid:f})
    unknown=dict(bpm=None,energy=None,confidence=None)
    assert features.get_features(fid)==unknown and not pa._database().exists()
    try:
        features.analyze([fid,'missing'])
        raise AssertionError()
    except ValueError:
        pass
    assert features.analyze([fid,fid])
    until=time.monotonic()+10
    while pa.status()['running']:
        assert time.monotonic()<until
        time.sleep(.01)
    assert pa.status()['done']==1
    with patch.object(catalog,'checked',side_effect=AssertionError), patch.object(pa,'_measure',side_effect=AssertionError):
        x=features.get_features(fid)
        assert x['bpm']==120 and 0<x['energy']<=1 and 0<x['confidence']<=1,x
        assert features.get_many([fid,'other'])=={fid:x,'other':unknown}
        with patch.dict(f,fp='changed'):
            assert features.get_features(fid)==unknown
        with patch.dict(f,stamp=[0,1,2,3]):
            assert features.get_features(fid)==unknown
    assert features._normalize(dict(energy=True,bpm=float('inf')))==unknown
    print('Cache, analyse explicite, invalidation et lecture groupée OK')
