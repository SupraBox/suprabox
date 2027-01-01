"""Disable and resume imports against a disposable queue without touching media."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import session_fixture
import activity
import module_policy
import pipeline as m
import server as s

with TemporaryDirectory() as tmp:
    for name in ('STATE','INBOX','LIBRARY','ARCHIVE','EXPORT'):
        base=Path(tmp)/name
        base.mkdir()
        setattr(m,name,base)
    s.init()
    cli=s.app.test_client()
    auth=('admin','test')
    statuses=('waiting','queued','queued_compare','queued_publish','precheck','review')
    for n,status in enumerate(statuses):
        s.save(dict(id=str(n),name=f'{n}.zip',status=status,manual=True,phase='Test',stamp='test'))
    before=s.jobs()
    s.db.close()
    s.guard_file.close()
    original=module_policy.enabled
    def disabled(key):
        return False if key=='imports' else original(key)
    with patch.object(module_policy,'enabled',side_effect=disabled):
        s.init()
        assert s.jobs()==before
        with patch.object(s,'jobs',side_effect=AssertionError),patch.object(s,'scan',side_effect=AssertionError):
            assert not s.step()
            api=cli.get('/api',auth=auth).json
            assert api['token'] and not api['jobs'] and not api['uploadable'] and not api['writable']
        s.scan()
        with patch.object(s.lib,'operations') as op,patch.object(s.wake,'wait',side_effect=StopIteration):
            try:
                s.worker()
            except StopIteration:
                pass
            op.__enter__.assert_not_called()
        for path in ('/action/scan/all','/action/retry/5','/action/publish/5','/action/compare/5',
                     '/import/decision/start/0','/import/decision/encode/4','/import/mapping/5'):
            res=cli.post(path,auth=auth,headers={'X-SupraBox':s.token},json={})
            assert res.status_code==403,(path,res.status_code,res.data)
        with patch.dict(s.lib.state,indexing='Test'):
            snapshot=activity.snapshot()
            assert not snapshot['queued'] and any(t['path']=='/library' for t in snapshot['tasks'])
            assert all(t['path']!='/traitement' for t in snapshot['tasks'])
        assert s.jobs()==before
    def enabled(key):
        return True if key=='imports' else original(key)
    with patch.object(module_policy,'enabled',side_effect=enabled):
        assert len(cli.get('/api',auth=auth).json['jobs'])==len(before)
        assert activity.snapshot()['queued']==4
        with patch.object(s,'scan'),patch.object(m,'prepare') as prepare,patch.object(m,'publish') as publish,patch.object(m,'enrich',return_value={}) as enrich:
            assert s.step()
            assert prepare.call_count+publish.call_count+enrich.call_count==1
    print('File préservée, lancement bloqué, index disponible et reprise OK')
