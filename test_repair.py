"""Public repair contract, approvals and rollback on generated files only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import threading
from flask import Flask
import catalog
import corrections
import library_ui as lib
import pipeline as m
import repair


with TemporaryDirectory() as tmp:
    for name in ('STATE','INBOX','ARCHIVE','LIBRARY'):
        p=Path(tmp)/name
        p.mkdir()
        setattr(m,name,p)
    m.TARGET='direct'
    old=m.ARCHIVE/'track.flac'
    opus=m.LIBRARY/'track.opus'
    source=m.INBOX/'track.flac'
    for p,n in [(old,15),(source,18)]:
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'anoisesrc=seed=49:duration={n}',p])
        a=m.FLAC(p)
        a.update(artist='Artist',album='Album',title='Title',discnumber='1',tracknumber='1',
                 disctotal='1',tracktotal='1',musicbrainz_albumid='12345678-1234-1234-1234-123456789abc')
        a.save()
    m.run(['ffmpeg','-loglevel','error','-i',old,'-c:a','libopus',opus])
    original=[m.digest(p) for p in (old,opus,source)]
    job=dict(id='test',status='error',stamp=m.stamp(source),name=source.name)
    files=[catalog.read(p,k,p.name,catalog.stamp(p)) for p,k in [(old,'archive'),(opus,'library')]]
    lib.albums={'a':dict(id='a',artist='Artist',album='Album',year='2024',files=files,flac=1)}
    app=Flask(__name__)
    repair.register(app,lambda:[job.copy()],lambda j,**kw:job.update(kw),threading.RLock())
    api=app.test_client()
    options=api.get('/repair/options').json
    body=dict(job='test',album='a',mode='replace',keep=True,encode=True,position='1-01')
    with patch.dict(lib.albums,{'opus':dict(id='opus',artist='Groupe Test',album='Signal 16',year='2015',files=[],flac=0,opus=16)}), patch.dict(job,duplicates=[dict(oldId='opus')]):
        result=api.get('/repair/options').json
        assert result['jobs'][0]['suggested']=='opus'
        assert any(a['flac']==0 and '16 Opus' in a['label'] for a in result['albums'])
        rejected=api.post('/repair/simulate',json=dict(body,album='opus'))
        assert rejected.status_code==409 and 'Aucun FLAC' in rejected.json['error']
    def simulate():
        with patch.object(repair.repair_audio,'_fingerprints',return_value=('ok',99)):
            response=api.post('/repair/simulate',json=body)
        assert response.status_code==200,response.json
        assert response.json['required']==['1-01']
        return dict(token=response.json['token'],approved=['1-01'],confirm=True)
    def apply(**kw):
        return api.post('/repair/apply',json=kw)
    assert api.post('/repair/simulate',json=dict(body,position='1-02')).status_code==409
    with lib.operations:
        assert api.post('/repair/simulate',json=body).status_code==409
    first=simulate()
    assert apply(**dict(first,approved=[])).status_code==409
    assert apply(**dict(first,confirm=False)).status_code==409
    body2=simulate()
    assert apply(**first).status_code==409
    assert original==[m.digest(p) for p in (old,opus,source)]
    source.touch()
    assert apply(**body2).status_code==409
    job['stamp']=m.stamp(source)
    third=simulate()
    with (patch.object(lib.jelly,'notify') as notify,
          patch.object(lib,'_resume') as resume,
          patch.object(catalog,'scan') as full_scan):
        result=apply(**third)
        assert result.status_code==200,result.json
        notify.assert_called_once_with([opus],'Modified')
        full_scan.assert_not_called()
        resume.assert_called_once()
        assert len(lib.data['pending'])==2
    assert job['status']=='done' and m.digest(source)==original[2]
    assert apply(**third).status_code==409
    assert m.FLAC(old).info.length>17 and m.OggOpus(opus).info.length>17
    journal=corrections.folder()/result.json['backup']/'journal.json'
    corrections.restore(json.loads(journal.read_text()))
    assert original==[m.digest(p) for p in (old,opus,source)]
    print('Repair simulation, stale and missing approvals, Opus notification and rollback OK')
