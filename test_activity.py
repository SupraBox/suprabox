"""The header must never scan the queue, expose file paths or block on media."""
from unittest.mock import patch
import session_fixture
import server
import activity as a

server.password=b'test'
c=server.app.test_client()
def get():
    return c.get('/api/activity',auth=('admin','test')).json

assert c.get('/api/activity').status_code==401
with patch.object(server,'jobs',side_effect=AssertionError), patch.dict(a._imports,clear=True):
    assert get()==dict(tasks=[],queued=0)
    a.update(dict(id='1',name='Album',phase='Encodage',status='running',progress=51))
    a.update(dict(id='2',name='Piste',phase='Attente',status='queued'))
    with patch.dict(a.lib.state,indexing='Empreintes · 1 / 12'),patch.dict(a.health_ui.state,running=True,done=2,total=5):
        d=get()
        assert len(d['tasks'])==4 and d['queued']==1
        assert d['tasks'][0]['done']==51 and d['tasks'][2]['total']==5
    for id in ('1','2'):
        a.update(dict(id=id,status='review'))
    assert not get()['tasks']
print('Activités en parallèle, droits et file sans accès disque OK')
