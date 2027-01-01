"""34 synthetic tracks, two releases in source tags, AppleDouble and a stale total."""
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch
import uuid
import shutil
import pipeline as m
import session_fixture
import server as s
import preferences
from mutagen.flac import FLAC

with TemporaryDirectory() as temp:
    root=Path(temp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,root/k)
        (root/k).mkdir()
    s.init()
    s.password=b'test'
    m.AUTO=True
    m.TARGET='direct'
    preferences.overrides['DUPLICATES']='ask'
    src=m.INBOX/'Album'
    src.mkdir()
    def uid():
        return str(uuid.uuid4())
    rid=uid()
    release=dict(id=rid,title='Double',media=[],date='2015',**{'artist-credit':[dict(name='Artiste',artist=dict(id=uid()))]})
    for d,count in enumerate((18,16),1):
        tracks=[]
        release['media'].append(dict(position=d,tracks=tracks,**{'track-count':count}))
        for n in range(1,count+1):
            i=n if d==1 else 18+n
            p=src/f'{35-i:02}.flac'
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=frequency={250+i*17}:duration=2','-ac','2',p])
            a=FLAC(p)
            a.update(album='Album' if d==1 else 'Album (Ré-édition)',title=f'Titre {i}',artist='Artiste',
                     tracknumber=str(i) if d==1 else f'{i}/35')
            if d==1:
                a['discnumber']='1'
            a.save()
            tracks.append(dict(id=uid(),position=n,title=f'Titre {i}',length=51000 if i==18 else 2000,recording=dict(id=uid())))
    stamp=m.stamp(src)
    for name in ('._01.flac','._foo','._cover.jpg','.DS_Store'):
        (src/name).write_bytes(b'AppleDouble')
    assert m.stamp(src)==stamp and len(m.flacs(src))==34
    link=src/'._link'
    link.symlink_to(src/'01.flac')
    try:
        m.stamp(src)
        assert False
    except ValueError:
        link.unlink()
    job=dict(id=uid(),name=src.name,stamp=stamp,status='error',progress=0,count=34)
    s.save(job)
    client=s.app.test_client()
    # Existing failed jobs have no saved hint. Read the tags again, not the random folder name.
    with patch('editions.candidates',return_value=dict(rows=[
            dict(id=uid(),tracks=17,date='2022'),dict(id=rid,tracks=34,date='2015')])) as search:
        result=client.post('/import/editions/'+job['id'],auth=('admin','test'),headers={'X-SupraBox':s.token})
        assert result.status_code==200 and result.json['rows'][0]['id']==rid
        assert search.call_args.args[0]['artist']=='Artiste' and search.call_args.args[0]['album']=='Album'
    def post(**fields):
        return client.post('/import/mapping/'+job['id'],auth=('admin','test'),headers={'X-SupraBox':s.token},
                           json=dict(release=rid,**fields))
    with patch('editions.remote',return_value=release),patch('import_review.pause',return_value=False),patch('duplicates.audit',return_value=([],'review')):
        view=post().json
        assert len(view['sources'])==34
        order=list(reversed(range(34)))
        version=view['version']
        assert post(version=version,order=[0]*34).status_code==422
        assert post(version='old',order=order).status_code==422
        assert post(version=version,order=order).status_code==204
        assert s.step()
        j,=s.jobs()
        assert j['status']=='review',j.get('phase')
        assert j['discCount']==2 and j['comparison']['rows'][17]['delta']==49
        assert j['comparison']['rows'][18]['output']['tracknumber']=='1'
        assert j['comparison']['rows'][18]['file']=='16.flac'
        prepared=sorted(m.flacs(m.STATE/'work'/j['id']/'flac'))
        layout,note=m.continuous_layout(m.flacs(src),prepared)
        assert '18 + 16' in note and '35' in note
        m.check_release(prepared,layout,rid)
        prepared[1],prepared[0]=prepared[0],prepared[1]
        try:
            m.continuous_layout(m.flacs(src),prepared)
            assert False
        except ValueError as exc:
            assert 'Ordre' in str(exc)
        assert m.stamp(src)==stamp and not list(m.ARCHIVE.iterdir()) and not list(m.LIBRARY.iterdir())
        def automatic(src,tmp,dest,choice):
            for p in prepared:
                shutil.copyfile(p,dest/p.name)
        with patch('pipeline.beet_import',automatic):
            retry=dict(job,id=uid(),choice=None)
            m.prepare(retry,retry.update)
            assert retry['status']=='review' and '18 + 16' in retry['discNotice'] and '35' in retry['discNotice']
        release['title']='Changed'
        assert post(version=version,order=order).status_code==422
        (src/'01.flac').touch()
        assert post().status_code==422
    print('AppleDouble, 18+16, associations manuelles, écart de durée, aucun envoi automatique OK')
