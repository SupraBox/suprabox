"""Audit API and report generation without access to a music library."""
from flask import Flask
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
import sys
import health_ui as h

app = Flask(__name__)
app.register_blueprint(h.bp)
client = app.test_client()
url = '/maintenance/health'
f = dict(root='archive', codec='FLAC', n=1, total=2, disc=1, discs=1, rel='track.flac')
assert h.inconsistencies([f,dict(f,n=2)]) == []
assert h.inconsistencies([f,dict(f,n=2),dict(f,total=1,root='library',codec='Opus')]) == []
assert 'incomplet' in h.inconsistencies([f])[0]
assert any('répété' in s for s in h.inconsistencies([f,f]))
assert any('manquant' in s for s in h.inconsistencies([dict(f,discs=2)]))
assert any('année' in s for s in h.inconsistencies([dict(f,year='2016'),dict(f,n=2,year='1986')]))
def inspect_file(track,deep):
    assert deep
    return dict(issues=['Pochette absente'],cover='',suspicion=60,reason='test')
pair = dict(oldId='A',newId='B',total=2,confirmed=2,bytes=900)
pairs = [pair,dict(pair,newId='C'),dict(pair,oldId='D',confirmed=1)]
modules = dict(audio_health=SimpleNamespace(inspect_file=inspect_file),
               duplicates=SimpleNamespace(repeated_tracks=lambda *args:[],collection=lambda albums,progress:pairs))
with TemporaryDirectory() as tmp, patch.object(h.m,'STATE',Path(tmp)), \
        patch.object(h.lib,'albums',{'A':dict(id='A',artist='X',album='Y',files=[f])}), \
        patch.object(h.lib,'data',dict(time=1,errors=['test'])), patch.dict(sys.modules,modules):
    assert client.get(url).json['report'] is None
    assert client.post(url,json={'deep':'yes'}).status_code==400
    with patch.object(h.threading,'Thread') as thread:
        assert client.post(url,json={'deep':True}).status_code==202
        assert client.post(url,json={'deep':True}).status_code==409
        assert client.get(url).json['running']
    h.run(True)
    report=client.get(url).json['report']
    summary=client.get(url+'?summary=1').json['report']
    assert summary['files']==1 and summary['deep'] and 'findings' not in summary
    assert report['files']==report['flagged']==1 and report['savings']==900
    assert report['errors']==['test'] and report['findings'][0]['tracks'][0]['suspicion']==60
    with patch.object(modules['audio_health'],'inspect_file',side_effect=h.worker_client.WorkerError):
        assert not h.run(True)
        assert 'Worker' in h.state['message']
        assert client.get(url).json['report']==report
    h.cancel.set()
    h.run(False)
    assert client.get(url).json['report']==report
    h.cancel.clear()
print('Library health OK')
