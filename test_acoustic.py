"""Offline acoustic regression tests."""
from pathlib import Path
from unittest.mock import patch
from tempfile import TemporaryDirectory
import uuid
import yaml
import acoustic
import batch_audio
import catalog
import maintenance
import pipeline as m
import session_fixture
import server
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

with TemporaryDirectory() as tmp:
    root=Path(tmp)
    for name in ('STATE','ARCHIVE','LIBRARY'):
        p=root/name
        p.mkdir()
        setattr(m,name,p)
    src=m.ARCHIVE/'one.flac'
    other=root/'other.flac'
    dst=m.LIBRARY/'one.opus'
    for i,path in enumerate((src,other)):
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
               f'aevalsrc=0.25*sin(6.283*t*({240+700*i}+90*sin(2*t)))+0.2*sin({2200+i*900}*t+300*sin(t*4)):d=23:s=48000','-ac','2',path])
    tags=dict(album='Album',artist='Artist',title='One',musicbrainz_albumid=str(uuid.uuid4()),
              musicbrainz_trackid=str(uuid.uuid4()),tracknumber='1',tracktotal='1')
    ref=FLAC(src)
    ref.update(tags)
    ref.save()
    def convert(p):
        m.run(['ffmpeg','-y','-loglevel','error','-i',p,'-c:a','libopus','-b:a','96k',dst])
        f=OggOpus(dst)
        f.update(tags)
        f.save()
    def scan(previous={}):
        files=catalog.scan(previous,print)['files']
        return files,next(iter(catalog.groups(files.values()).values()))
    convert(src)
    initial,album=scan()
    assert album['evidence']['state']=='ok',album
    print(album['evidence'])
    short=[dict(f,seconds=6.093,fp='short-'+f['codec']) for f in initial.values()]
    for row in short:
        acoustic.cache(row['fp']).write_bytes(bytes(range(112)))
    def regroup():
        return next(iter(catalog.groups(short).values()))
    partial=regroup()
    assert partial['evidence']['shortOnly'] and partial['issue'] and partial['evidence']['state']=='missing'
    assert all(f['audio']['short'] for f in partial['files'])
    short[0]['seconds']=23
    assert not regroup()['evidence'].get('shortOnly')
    short[0]['seconds']=6.093
    acoustic.cache(short[0]['fp']).unlink()
    assert not regroup()['evidence'].get('shortOnly')
    f=OggOpus(dst)
    f['artist']='Unknown'
    f['title']='Unknown'
    f['album']='Other'
    del f['musicbrainz_albumid'],f['musicbrainz_trackid']
    f.save()
    ref['comment']='New tags'
    ref.save()
    with patch('acoustic.subprocess.run',side_effect=AssertionError('unexpected fpcalc')):
        cached,pair=scan(initial)
        assert pair['match'] and pair['evidence']['ok']==1 and pair['issue']
    convert(other)
    changed,bad=scan(cached)
    print(bad['evidence'])
    assert bad['issue'] and bad['evidence']['state'] in ('different','uncertain')
    bad['issue']=''
    try:
        maintenance.stage(bad,'opus',None,print)
        raise AssertionError('unsafe stage')
    except ValueError as exc:
        assert 'Audio' in str(exc),exc
    rows,_=batch_audio.simulate(bad,dict(ops=['encode'],threshold=192,force=False),root,{},print)
    assert rows[0]['reason'].startswith('Bloqué') and not rows[0]['encode']
    assert acoustic.compare((),())[0]=='missing'
    assert acoustic.compare(tuple(range(100)),tuple(i^0xff for i in range(100)))[0]=='uncertain'
    for mode,choice,success,expected in [('off',None,False,[False]),('fallback',None,False,[False,True]),
            ('fallback',None,True,[False]),('fallback',str(uuid.uuid4()),False,[False]),('always',None,True,[True])]:
        calls=[]
        with TemporaryDirectory() as temp:
            temp=Path(temp)
            out=temp/'out'
            out.mkdir()
            def run(args):
                config=yaml.safe_load((temp/'config.yaml').read_text())
                calls.append('chroma' in config['plugins'])
                assert 'acoustid' not in config and 'submit' not in args
                if success:
                    (out/'track.flac').touch()
            with patch.object(m,'MODE',mode),patch.object(m,'run',run):
                m.beet_import(m.ARCHIVE,temp,out,choice)
            assert calls==expected
    server.password=b'test'
    client=server.app.test_client()
    auth=('admin','test')
    assert client.get('/dependencies').status_code==401
    assert client.post('/dependencies',auth=auth).status_code==403
    rows=client.get('/dependencies',auth=auth).json['rows']
    assert {'FFmpeg','beets','Chromaprint'}<={r['name'] for r in rows}
    for path in ('/traitement','/maintenance','/library'):
        html=client.get(path,auth=auth).text
        assert html.count('aria-current="page"')==1 and f'href="{path}" aria-current' in html
    print('Local match, cache, conflicting audio, modes, dependency inventory and navigation OK')
