"""Offline administrator history and indexed queue reads on an isolated database."""
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch

import session_fixture
import server as s
import pipeline as m
import import_review
import performance

with TemporaryDirectory() as tmp:
    for name in ('STATE','INBOX','LIBRARY','ARCHIVE','EXPORT'):
        base=Path(tmp)/name
        base.mkdir()
        setattr(m,name,base)
    s.init()
    cli=s.app.test_client()
    auth=('admin','test')
    def history():
        r=cli.get('/api',auth=auth)
        assert r.status_code==200,r.data
        return r.json['jobs']

    count=1500
    def record(n):
        return dict(id=str(n),name='sample.zip',status='done',artist='Demo',album='Sample',
                    stamp='private',zipStamp='private',hashes={f'{i}.flac':'a'*64 for i in range(18)})
    with s.db:
        s.db.executemany('INSERT INTO jobs VALUES (?,?)',((str(i),json.dumps(record(i))) for i in range(count)))
    queries=[]
    s.db.set_trace_callback(queries.append)
    with patch.object(performance,'cache',wraps=performance.cache) as cache:
        start=time.perf_counter()
        first=history()
        cold=time.perf_counter()-start
        assert len(first)==count and first[0]['id']==str(count-1)
        assert not any({'hashes','stamp','zipStamp'} & row.keys() for row in first)
        assert first[0]['plannedPath']=='Demo/Sample'
        queries.clear()
        start=time.perf_counter()
        assert history()==first
        warm=time.perf_counter()-start
        cache.assert_any_call('import_history',False)
        cache.assert_any_call('import_history',True)
        assert not any('FROM jobs' in q for q in queries)
        print(f'{count} jobs: /api first {cold*1000:.1f} ms, repeat {warm*1000:.1f} ms, no history SELECT')
    assert s.job_by_id('123')==record(123)
    assert s.job_by_id('absent') is None
    assert s.jobs()[0]==record(count-1)
    job=record(count)
    s.save(job,status='review')
    assert history()[0]['status']=='review'
    # Directory existence must not be cached with the JSON snapshot.
    folder=m.STATE/'work'/job['id']/'opus'
    folder.mkdir(parents=True)
    assert history()[0]['opusPath']==str(folder)+'/'
    folder.rmdir()
    assert 'opusPath' not in history()[0]
    with sqlite3.connect(m.STATE/'queue.sqlite') as external:
        external.execute('DELETE FROM jobs WHERE id=?',(job['id'],))
    assert history()==first
    s.db.execute('DELETE FROM jobs WHERE id=?',('1',))
    assert len(history())==count-1
    s.db.rollback()
    assert history()==first
    with patch.object(import_review,'_MAX_HISTORY',1),patch.object(import_review,'_history',None):
        assert history()==first and import_review._history is None
    with s.lib.operations,patch.object(s,'jobs',side_effect=AssertionError('queue locked')):
        result=cli.post('/edition-preview/123',auth=auth,headers={'X-SupraBox':s.token})
        assert result.status_code==409 and result.json['busy']
    print('History invalidation, privacy, live paths, transaction rollback and busy response OK')
