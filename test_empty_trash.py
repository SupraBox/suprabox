"""Empty confirmed lots only, including discarded sources. No production mounts."""
from pathlib import Path
from tempfile import TemporaryDirectory
import json
import session_fixture
import server as s
import trash
import pipeline as m

with TemporaryDirectory() as tmp:
    m.STATE=Path(tmp)
    s.password=b'test'
    cli=s.app.test_client()
    auth=('admin','test')
    url='/collection/trash/empty'
    def add(key,source=False):
        folder=trash.root()/(key*32)
        folder.mkdir(parents=True)
        (folder/'0').write_bytes(b'demo')
        job=dict(time=123,artist='A',album='B',rows=[dict(root='inbox' if source else 'library',
                 rel='demo',stamp=[4,0,0,0])])
        if source:
            job['source']='demo'
        (folder/'manifest.json').write_text(json.dumps(job))
        return folder
    def snapshot():
        return {j['id']:j['version'] for j in cli.get('/collection/trash',auth=auth).json}
    def post(entries,confirm=True):
        return cli.post(url,auth=auth,headers={'X-SupraBox':s.token},
                        json=dict(entries=entries,confirm=confirm)).status_code
    a=add('a')
    first=snapshot()
    b=add('b',True)
    entries=snapshot()
    assert cli.post(url).status_code==401 and cli.post(url,auth=auth).status_code==403
    assert post(entries,False)==400 and post(first)==400
    with s.lib.operations:
        assert post(entries)==409
    (b/'extra').touch()
    assert post(entries)==400 and a.exists() and b.exists()
    (b/'extra').unlink()
    backup=m.STATE/'backups'
    backup.mkdir()
    (backup/'demo').touch()
    (trash.root()/('c'*32)).symlink_to(backup)
    trash.days=0
    assert post(entries)==204 and not a.exists() and not b.exists()
    assert (backup/'demo').exists() and post(entries)==400 and not snapshot()
    assert trash.days==0
print('Confirmed empty, blocked stale requests, locks, source lots and protected backups OK')
