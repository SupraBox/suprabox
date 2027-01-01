"""Filesystem counters and authenticated storage view, without real media."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import os
import session_fixture
import server, storage, pipeline as m

mounts=[(Path('/archive'),'FLAC'),(Path('/library'),'Jellyfin'),(Path('/inbox'),'Entrée')]
def fs(path):
    if path.name=='inbox':
        raise PermissionError()
    return SimpleNamespace(f_frsize=1024, f_blocks=100, f_bfree=15, f_bavail=10,
                           f_flag=os.ST_RDONLY if path.name=='library' else 0)
with patch.object(storage,'mounts',return_value=mounts),patch.object(Path,'stat',return_value=SimpleNamespace(st_dev=10,st_uid=33,st_gid=33,st_mode=0o40755)), \
        patch('storage.os.statvfs',side_effect=fs),patch('storage.os.access',return_value=True):
    report=storage.report(dict(time=1, files={'a':dict(root='archive',stamp=[321])}))
    assert len(report['volumes'])==1 and len(report['unavailable'])==1
    v=report['volumes'][0]
    assert v['percent']==85 and v['available']==10240 and v['reserved']==5120
    assert v['mounts'][0]['indexed']==321 and v['mounts'][1]['access']=='Lecture seule'
    assert report['account']['uid']==os.geteuid()
    assert report['unavailable'][0]['reason'].startswith('Accès refusé')
    a,b=v['mounts']
    assert a['permissions']['writable'] and not a['permissions']['readonly']
    assert b['permissions']['readonly'] and not b['permissions']['writable']
    assert b['permissions']['mode']=='0755' and b['permissions']['uid']==33
    with patch('storage.os.access',side_effect=lambda path,mode: not mode & os.W_OK), patch(
            'storage.os.listxattr',return_value=['system.posix_acl_access','system.posix_acl_default']):
        _,rights,_=storage.measure(Path('/archive'))
        assert rights['acl'] and rights['inherit'] and rights['readable']
        assert not rights['writable'] and not rights['readonly']
    with patch('storage.os.listxattr',side_effect=OSError()):
        assert storage.measure(Path('/archive'))[1]['acl'] is None
with patch.object(m,'TARGET','lidarr'):
    assert any(p==m.EXPORT for p,_ in storage.mounts())
server.password=b'test'
client=server.app.test_client()
for url in ['/storage','/api/storage']:
    assert client.get(url).status_code==401
    assert client.get(url,auth=('admin','test')).status_code==200
assert 'storage.js' in client.get('/storage?embedded=1',auth=('admin','test')).text
assert any(r['path']=='/tmp' for v in client.get('/api/storage',auth=('admin','test')).json['volumes'] for r in v['mounts'])
print('Stockage partagé, droits, espace réservé, montage inaccessible et authentification OK')
