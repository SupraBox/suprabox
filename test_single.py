"""Single FLAC and ZIP arriving together, offline."""
from pathlib import Path
import tempfile
import uuid
import zipfile
from mutagen.flac import FLAC
import pipeline as m
import session_fixture
import server as s

with tempfile.TemporaryDirectory() as tmp:
    root=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,root/k)
        (root/k).mkdir()
    s.delay=180
    s.password=b'demo'
    s.init()
    m.AUTO=False
    m.DELETE_ZIP=True
    single=m.INBOX/'Single.FLAC'
    archive=m.INBOX/'Album.zip'
    def generate(path,title,hz):
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
               f'sine=frequency={hz}:duration=3','-ac','2',path])
        a=FLAC(path)
        a.update(dict(artist='Test',title=title,album=title,tracknumber='1',tracktotal='1',
                      musicbrainz_albumid=str(uuid.uuid4()),musicbrainz_trackid=str(uuid.uuid4())))
        a.save()
    generate(single,'Single',330)
    original=single.read_bytes()
    generate(root/'01.flac','Album',440)
    with zipfile.ZipFile(archive,'w') as z:
        z.write(root/'01.flac','Album/01.flac')
    assert s.step()
    jobs={j['name']:j for j in s.jobs()}
    assert jobs['Album']['status']=='review',jobs
    assert jobs[single.name]['status']=='waiting' and jobs[single.name]['count']==1
    client=s.app.test_client()
    assert client.post('/import/decision/start/'+jobs[single.name]['id'],auth=('admin','demo'),
                       headers={'X-SupraBox':s.token}).status_code==204
    assert s.step()
    job=next(j for j in s.jobs() if j['name']==single.name)
    assert job['status']=='review' and job['album']=='Single',job
    assert m.enrich(job)['comparison']
    assert single.read_bytes()==original and not archive.exists()
    client=s.app.test_client()
    def send(name,data):
        def post(url,**kw):
            return client.post('/import/zip'+url,headers={'X-SupraBox':s.token},auth=('admin','demo'),**kw)
        token=post('',json=dict(name=name,size=len(data))).json['id']
        return post('/'+token+'?offset=0',data=data,content_type='application/octet-stream').status_code
    assert send('bad.flac',b'wrong')==400 and not (m.INBOX/'bad.flac').exists()
    assert send('Web.flac',original)==201 and (m.INBOX/'Web.flac').read_bytes()==original
    print('ZIP et single indépendants, comparaison et dépôt web OK')
    s.scan()
    s.delay=180
    for name,entries,expected in [('Empty.zip',['readme.txt'],'Aucune piste'),
                                  ('Many.zip',['A/01.flac','B/02.flac'],'2 dossiers (A, B)')]:
        zip_path=m.INBOX/name
        with zipfile.ZipFile(zip_path,'w') as z:
            for entry in entries:
                z.writestr(entry,original)
        assert s.step()
        failed=next(j for j in s.jobs() if j['name']==name)
        assert failed['archiveLayoutError'] and expected in failed['phase'],failed
        assert zip_path.exists() and not zip_path.with_suffix('').exists()
    print('Archives vides ou réparties sur plusieurs dossiers distinguées et conservées')

    partial=m.INBOX/'Partiel.flac'
    partial.write_bytes(original)
    tags=FLAC(partial)
    tags['tracktotal']='12'
    tags.save()
    s.scan()
    def partial_job():
        return next(j for j in s.jobs() if j['name']==partial.name)
    def action(url):
        return client.post(url+partial_job()['id'],auth=('admin','demo'),
                           headers={'X-SupraBox':s.token}).status_code
    assert action('/import/decision/start/')==204
    assert s.step() and partial_job()['status']=='error'
    assert 'incomplet' in partial_job()['phase'] and partial.exists()
    tags['tracktotal']='1'
    tags.save()
    assert action('/action/retry/')==204
    assert s.step() and partial_job()['status']=='review'
    print('Single incomplet refusé, source conservée et relance immédiate OK')
