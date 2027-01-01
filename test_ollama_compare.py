"""Authenticated comparison, bounded persistence, cancellation and restart."""
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch

import pipeline
import ollama_compare as compare
import session_fixture
import server

path='/admin/ollama/compare'
cfg=dict(enabled=False,url='http://ollama:11434',model='first')
auth=('admin','trial')
gate=threading.Event()
entered=threading.Event()
calls=[]

def measure(config,prompt,schema):
    assert config['url']==cfg['url']
    entered.set()
    assert gate.wait(5)
    item=next(c for c in compare.CASES if c['prompt']==prompt)
    assert schema==item['schema']
    calls.append(config['model'])
    if len(calls)==2:
        raise ValueError('secret')
    value=dict(item['expected'])
    if len(calls)==3:
        value['count']=99
    return value,dict(elapsedMs=723,loadMs=21,loadedBefore=False)

with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline,'STATE',Path(tmp)), \
        patch.object(compare.client,'config',return_value=cfg), \
        patch.object(compare.client,'discover',return_value=['first','second']), \
        patch.object(compare.client,'measure',side_effect=measure):
    server.password=b'trial'
    c=server.app.test_client()
    def send(action='start',**options):
        return c.post(path,json=dict(action=action,**options),headers={'X-SupraBox':server.token},auth=auth)
    def finished():
        for _ in range(300):
            data=c.get(path,auth=auth).json
            if not data['active']:
                return data['history'][0]
            time.sleep(.01)
        raise AssertionError('stalled')
    assert c.get(path).status_code==401 and c.post(path,auth=auth).status_code==403
    for models in ([],['x'],['first','first'],['cloud'],['first','second','third','fourth'],[{}]):
        assert send(models=models).status_code==400
    assert send(models=['first'],label='Mesure initiale').json['active']['total']==4
    assert entered.wait(1)
    assert send(models=['first']).status_code==409
    assert send('stop').json['active']['status']=='stopping'
    gate.set()
    assert finished()['status']=='stopped' and len(calls)==1
    assert send(models=['second','first'],url='http://ignored').status_code==200
    run=finished()
    assert run['status']=='done' and calls==['first']+['second']*4+['first']*4
    rows=run['results']
    assert len(rows)==8 and not rows[0]['valid'] and not rows[1]['success'] and rows[1]['valid']
    assert all(r['success'] for r in rows[2:])
    assert 'secret' not in compare._path().read_text()
    assert not (Path(tmp)/'ollama.json').exists()
    with patch.object(compare,'LIMIT',2):
        compare._record(dict(id='restart',status='running'))
        assert finished()['status']=='stopped' and len(compare._read())==2
print('Comparateur, droits, arrêt, mesures et historique OK')
