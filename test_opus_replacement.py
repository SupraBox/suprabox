"""One different recording among 28 matched positions, on a prepared import."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import shutil
import uuid
import time
import acoustic
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import session_fixture
import server as s
import duplicates as d
import pipeline as m
import library_ui as lib
import trash

with TemporaryDirectory() as tmp:
    root=Path(tmp)
    for name in ('STATE','INBOX','LIBRARY','ARCHIVE','EXPORT'):
        base=root/name
        base.mkdir()
        setattr(m,name,base)
    s.init()
    m.TARGET='direct'
    m.AUTO=True
    m.CLEAN=False
    source=m.INBOX/'album'
    existing=m.LIBRARY/'Artist'/'Album'
    jid=uuid.uuid4().hex
    release=str(uuid.uuid4())
    work=m.STATE/'work'/jid
    for folder in (source,existing,work/'opus',work/'flac'):
        folder.mkdir(parents=True)
    master=root/'sample.flac'
    def generate(freq,dest):
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
               f'aevalsrc=0.25*sin(6.283*t*({freq}+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=18:s=48000',
               '-ac','2',dest])
    generate(240,master)
    generate(880,root/'different.flac')
    for name,src,rate in [('old',master,134),('new',master,265),('different',root/'different.flac',134)]:
        m.run(['ffmpeg','-loglevel','error','-i',src,'-c:a','libopus','-vbr','off','-b:a',str(rate)+'k',root/(name+'.opus')])
    hashes={}
    for n in range(1,29):
        fields=dict(tracknumber=str(n),tracktotal='28',title=f'Title {n}',album='Album',artist='Artist',
                    musicbrainz_albumid=release,musicbrainz_trackid=str(uuid.uuid4()))
        for folder,sample in [(existing,root/('different.opus' if n==17 else 'old.opus')),
                              (work/'flac',master),(work/'opus',root/'new.opus')]:
            path=folder/(str(n)+sample.suffix)
            shutil.copyfile(sample,path)
            tags=(FLAC if path.suffix=='.flac' else OggOpus)(path)
            tags.update(fields)
            tags.save()
            if folder!=existing:
                hashes[path.name]=m.digest(path)
            if path.suffix=='.flac':
                shutil.copyfile(path,source/path.name)
    originals={p.name:m.digest(p) for p in existing.iterdir()}
    lib.refresh()
    hits=d.detect(work/'opus',lib.albums,lambda **kw:None)
    hit,=hits
    assert (hit['matched'],hit['total'],hit['confirmed'])==(28,28,27),hit
    assert not hit['replaceable'] and not hit['better'] and d.decision(hits,'better',True)=='review'
    for change in (dict(matched=27),dict(confirmed=0),dict(codec='MP3')):
        assert not d.review_audio(dict(hit,**change))
    album=lib.albums[hit['oldId']]
    fake=dict(album['files'][0],root='archive',codec='FLAC')
    with patch.dict(album,files=album['files']+[fake]):
        try:
            d.voluntary_target(hit,lib.albums)
            raise AssertionError('Existing FLAC accepted')
        except ValueError:
            pass
    job=dict(id=jid,artist='Artist',album='Album',publishedFolder='New',plannedPath='Artist/New',
             count=28,name=source.name,release=release,stamp=m.stamp(source),hashes=hashes,status='review',duplicates=hits)
    s.save(job)
    cli=s.app.test_client()
    auth=('admin','test')
    def post(url,**data):
        return cli.post(url+jid,auth=auth,headers={'X-SupraBox':s.token},data=dict(version=d.token(hits),**data))
    with patch.object(m,'prepare',side_effect=AssertionError('unexpected preparation')),patch('delivery.encode',side_effect=AssertionError('unexpected encode')):
        s.scan()
        assert post('/action/replace/').status_code==409
        with patch.object(s,'jobs',side_effect=AssertionError('full history read')):
            start=time.perf_counter()
            result=post('/edition-preview/')
            cold=time.perf_counter()-start
            assert result.status_code==200,result.data
            start=time.perf_counter()
            with patch.object(acoustic,'calculate',side_effect=AssertionError('unexpected packet scan')):
                plan=post('/edition-preview/').json
            warm=time.perf_counter()-start
            print(f'28 positions: first {cold*1000:.1f} ms, repeat {warm*1000:.1f} ms')
            assert plan['ticket']!=result.json['ticket'] and plan['rows']==result.json['rows']
            assert post('/action/edition/',ticket=result.json['ticket'],confirm='audio-difference').status_code==409
            for ext in ('flac','opus'):
                path=work/ext/('17.'+ext)
                original=path.read_bytes()
                path.write_bytes(original+b'changed')
                assert post('/edition-preview/').status_code==409
                path.write_bytes(original)
            with patch.object(acoustic,'calculate',wraps=acoustic.calculate) as calculate:
                assert d.edition_preview(job,lib.albums)['audioReview']
                assert calculate.call_count==56
        assert plan['audioReview'] and plan['unconfirmed']==1
        row,=[r for r in plan['rows'] if r['state']!='ok']
        assert row['old']['position']==row['new']['position']=='1-17'
        for key,path in [('existingId',existing/'17.opus'),('previewId',work/'opus'/'17.opus')]:
            response=cli.get('/listen/stream/'+row[key],auth=auth)
            assert response.status_code==200 and response.data==path.read_bytes()
            response.close()
        assert not trash.summary() and len(list(existing.iterdir()))==28
        assert post('/action/edition/',ticket=plan['ticket'],confirm='edition').status_code==409
        assert post('/action/edition/',ticket=plan['ticket'],confirm='audio-difference').status_code==204
        with patch.object(trash,'days',trash.days+1):
            assert s.step() and s.jobs()[0]['status']=='review' and not trash.summary()
        ticket=post('/edition-preview/').json['ticket']
        assert post('/action/edition/',ticket=ticket,confirm='audio-difference').status_code==204
        with patch('jelly.notify'),patch('library_ui._resume'):
            assert s.step() and s.jobs()[0]['status']=='done',s.jobs()[0]['phase']
    backup,=trash.summary()
    assert len(backup['files'])==28 and not list(existing.glob('*.opus'))
    for base,ext in [(m.ARCHIVE,'flac'),(m.LIBRARY,'opus')]:
        assert m.matches(base/'Artist/New',job,ext)
    trash.restore(backup['id'],lambda *args:None)
    assert originals=={p.name:m.digest(p) for p in existing.iterdir()}
    print('28/28, 27 concordances, A/B, reprise, accord spécifique, publication et restauration OK')
