"""Lossless inputs exercised end-to-end on temporary local sources."""
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4
from zipfile import ZipFile
from flask import Flask
from mutagen.mp4 import MP4, MP4FreeForm
from mutagen.flac import FLAC
import pipeline as m
import upload

with TemporaryDirectory() as tmp:
    root=Path(tmp).resolve()
    for key in ('INBOX','ARCHIVE','LIBRARY','STATE','EXPORT'):
        setattr(m,key,root/key)
        (root/key).mkdir()
    m.AUTO=m.DELETE_ZIP=m.CLEAN=True
    m.TARGET='direct'
    app=Flask(__name__)
    upload.register(app,Event())
    client=app.test_client()
    def send(path):
        start=client.post('/import/zip',json=dict(name=path.name,size=path.stat().st_size))
        assert start.status_code==200,start.data
        return client.post('/import/zip/'+start.json['id']+'?offset=0',data=path.read_bytes())
    for name,codec in [('song.M4A','alac'),('invalid.m4a','aac'),('pcm.wav','pcm_s16le'),('pcm.aiff','pcm_s24be')]:
        path=root/name
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=320:duration=3','-c:a',codec,path])
        if codec=='alac':
            track=MP4(path)
            track['©ART']=['Demo']
            track['©alb']=['Album']
            track['©nam']=['Titre']
            track['trkn']=[(1,1)]
            for tag in ('Album','Track'):
                track[f'----:com.apple.iTunes:MusicBrainz {tag} Id']=[MP4FreeForm(str(uuid4()).encode())]
            track.save()
        response=send(path)
        if codec=='aac':
            assert response.status_code==400 and not (m.INBOX/name).exists()
        else:
            assert response.status_code==201,response.data
            original=m.INBOX/name
            assert m.source_count(original)==1
            folder=m.source_folder(original,root/(name+'-copy'))
            assert len(m.flacs(folder))==1 and original.read_bytes()==path.read_bytes()
    archive=m.INBOX/'Album.zip'
    with ZipFile(archive,'w') as z:
        z.write(root/'song.M4A','album/song.M4A')
    before=archive.read_bytes()
    job=dict(id='demo',name=archive.name,stamp=m.stamp(archive))
    m.prepare(job,job.update)
    assert job['status']=='review' and job['converted'][0]['codec']=='alac'
    assert m.enrich(job)['comparison']
    m.publish(job,job.update)
    assert job['status']=='done' and archive.read_bytes()==before
    assert FLAC(next(m.ARCHIVE.rglob('*.flac')))['title']==['Titre']
    source=m.INBOX/'folder'
    source.mkdir()
    (source/'pcm.wav').write_bytes((root/'pcm.wav').read_bytes())
    (source/'song.flac').write_bytes(next(m.ARCHIVE.rglob('*.flac')).read_bytes())
    assert m.source_count(source)==2
    version=m.stamp(source)
    assert len(m.flacs(m.source_folder(source,root/'mixed')))==2 and m.stamp(source)==version
    (source/'pcm.flac').write_bytes((source/'song.flac').read_bytes())
    try:
        m.source_folder(source,root/'collision')
    except ValueError:
        pass
    else:
        raise AssertionError('Collision silencieuse')
    print('ALAC, WAV, AIFF, refus AAC, dépôt, publication, ZIP intact et collision OK')
