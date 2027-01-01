"""Offline administration and browser imports."""
import io
import os
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch, Mock
import session_fixture
import server, jelly, jelly_config as jc, pipeline as m, upload

with tempfile.TemporaryDirectory() as tmp:
    m.STATE=Path(tmp)
    m.INBOX=m.STATE/'inbox'
    m.INBOX.mkdir()
    server.password=b'demo'
    server.init()
    client=server.app.test_client()
    auth=('admin','demo')
    headers={'X-SupraBox':server.token}
    endpoint='/admin/jellyfin'
    def post(path,**kwargs):
        return client.post(path,headers=headers,auth=auth,**kwargs)
    uid='b'*32
    cfg=dict(action='test',url='https://demo.invalid',key='test-secret',users=[uid])
    result=Mock(status_code=200)
    result.json.return_value=[dict(Name='Demo',Id=uid)]
    assert client.get(endpoint).status_code==401
    assert client.post(endpoint,auth=auth,json=cfg).status_code==403
    with patch.object(jc.requests,'get',return_value=result) as remote:
        assert post(endpoint,json=cfg).json['users']=={uid:'Demo'}
        assert not jc.path().exists()
        cfg['action']='save'
        assert 'test-secret' not in post(endpoint,json=cfg).text
        assert jc.path().stat().st_mode & 0o777==0o600
        assert jc.connection()['users'][uid]=='Demo' and jelly.enabled()
        assert 'test-secret' not in client.get(endpoint,auth=auth).text
        assert post(endpoint,json=dict(cfg,key='')).status_code==200
        assert post(endpoint,json=dict(cfg,key='',url='http://elsewhere.invalid')).status_code==400
        assert remote.call_count==3
        assert not remote.call_args.kwargs['allow_redirects']
        result.status_code=401
        assert post(endpoint,json=dict(cfg,key='bad')).status_code==403
        assert jc.connection()['key']=='test-secret'
        assert post(endpoint,json=dict(action='disconnect')).status_code==200
        assert not jelly.enabled() and uid not in jc.connection()['users']

    def archive(name):
        buf=io.BytesIO()
        with zipfile.ZipFile(buf,'w') as z:
            z.writestr(name,b'x'*600000)
        return buf.getvalue()
    base='/import/zip'
    blob=archive('Album/01.flac')
    def start(name,size=len(blob)):
        return post(base,json=dict(name=name,size=size))
    def chunk(token,data,offset=0):
        return post(base+'/'+token+'?offset='+str(offset),data=data,content_type='application/octet-stream')
    for bad in ['../album.zip','/x.zip','.hidden.zip','test.rar']:
        assert start(bad).status_code==400
    assert start('big.zip',upload.LIMIT+1).status_code==400
    with patch('upload.os.access',return_value=False):
        assert start('example.zip').status_code==403
    name='Édition spéciale.ZIP'
    token=start(name).json['id']
    assert chunk(token,blob[:10]).status_code==202
    server.scan()
    assert not server.jobs()
    assert chunk(token,blob[10:],10).status_code==201
    assert (m.INBOX/name).read_bytes()==blob
    assert start(name).status_code==409
    server.scan()
    assert server.jobs()[0]['status']=='queued'
    for invalid in [b'junk',archive('../bad.flac'),archive('song.mp3')]:
        token=start('bad.zip',len(invalid)).json['id']
        assert chunk(token,invalid).status_code==400
    token=start('cancel.zip').json['id']
    assert post(base+'/'+token+'?cancel=1',data=b'').status_code==204
    assert list(m.INBOX.iterdir())==[m.INBOX/name]
    print('Jellyfin, confidentialité, transferts ZIP, doublons et annulation OK')
    def action(kind,job,**body):
        return post('/action/'+kind+'/'+job['id'],data=body)
    job=server.jobs()[0]
    assert action('remove',job).status_code==409
    assert action('ignore',job).status_code==204
    version=action('removal',job).json['version']
    assert action('remove',job).status_code==409
    assert action('remove',job,confirm=version).status_code==204
    assert not server.jobs() and not (m.INBOX/name).exists()
    import trash
    entry=trash.summary()[0]
    assert entry['source'] and entry['files']==['/inbox/'+name]
    trash.days=2
    trash.purge(entry['time']+86400)
    assert trash.summary()
    (m.INBOX/name).write_bytes(b'conflict')
    try:
        trash.restore(entry['id'],print,server.source_restored)
        raise AssertionError('Écrasement')
    except ValueError:
        assert (m.INBOX/name).read_bytes()==b'conflict'
    (m.INBOX/name).unlink()
    trash.restore(entry['id'],print,server.source_restored)
    server.scan()
    assert server.jobs()[0]['status']=='ignored' and (m.INBOX/name).read_bytes()==blob
    job=server.jobs()[0]
    action('remove',job,confirm=action('removal',job).json['version'])
    entry=trash.summary()[0]
    trash.purge(entry['time']+2*86400)
    assert not trash.summary()
    for changed in (False,True):
        folder=m.INBOX/'Demo'
        folder.mkdir()
        (folder/'01.flac').write_bytes(b'demo')
        (folder/'folder.jpg').write_bytes(b'photo')
        server.scan()
        job=server.jobs()[0]
        action('ignore',job)
        info=action('removal',job).json
        assert info['files']==2
        if changed:
            (folder/'01.flac').write_bytes(b'changed')
            assert action('remove',job,confirm=info['version']).status_code==409
            assert (folder/'01.flac').read_bytes()==b'changed'
        else:
            assert action('remove',job,confirm=info['version']).status_code==204
            assert not folder.exists()
            entry=trash.summary()[0]
            trash.days=0
            trash.purge(entry['time']+100*86400)
            trash.restore(entry['id'],print,server.source_restored)
            assert (folder/'01.flac').read_bytes()==b'demo'
            assert (folder/'folder.jpg').read_bytes()==b'photo'
            job=server.jobs()[0]
            action('remove',job,confirm=action('removal',job).json['version'])
    print('Suppression confirmée, source modifiée et fichiers annexes OK')
    for name in ('single.flac','album.zip'):
        source=m.INBOX/name
        source.write_bytes(blob)
        server.scan()
        job=next(j for j in server.jobs() if j['name']==name)
        server.save(job,status='done')
        assert action('removal',job).status_code==409
        server.save(job,repairBackup='a'*32)
        info=action('removal',job).json
        assert info['repair'] and action('remove',job).status_code==409
        assert action('remove',job,confirm=info['version']).status_code==204
        saved=next(j for j in server.jobs() if j['id']==job['id'])
        assert saved['status']=='done' and saved['sourceTrashed'] and saved['repairBackup']=='a'*32
        assert not source.exists() and action('removal',job).status_code==409
        entry=next(t for t in trash.summary() if t['files']==['/inbox/'+name])
        trash.restore(entry['id'],print,server.source_restored)
        assert source.read_bytes()==blob and action('remove',job,confirm=info['version']).status_code==409
    print('Sources de réparation FLAC et ZIP, historique, confirmation et restauration OK')
