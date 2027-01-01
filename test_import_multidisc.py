"""One flat ZIP, two discs. Real codecs, simulated remote metadata."""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch
import uuid
import zipfile

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import pipeline as m
import session_fixture
import server as s
import library_ui as lib
import organize
import preferences


def reject(fn,reason):
    try:
        fn()
    except (ValueError,FileExistsError) as exc:
        assert reason in str(exc),exc
    else:
        raise AssertionError(reason)


with TemporaryDirectory() as tmp:
    root=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,root/k)
        (root/k).mkdir()
    s.init()
    m.AUTO=m.DELETE_ZIP=m.CLEAN=False
    m.TARGET='direct'
    preferences.overrides['FOLDER_LAYOUT']='year'
    s.delay=180
    release=str(uuid.uuid4())
    media=[]
    files={}
    for d,count in enumerate((15,6),1):
        tracks=[]
        media.append(dict(position=d,tracks=tracks))
        for n in range(1,count+1):
            rec=str(uuid.uuid4())
            tracks.append(dict(position=n,recording=dict(id=rec)))
            p=root/f'{22-len(files):02}.flac'
            files[d,n]=p
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
                   f'sine=frequency={250+25*len(files)}:duration=2','-ac','2',p])
            a=FLAC(p)
            a.update(dict(date="2006",genre=['Jazz','Soul'],arranger=['A','B'],replaygain_track_gain='-2 dB',artist='L’Orbite Test',album='Deux lunes de papier',title=f'Titre {n}',
                          discnumber=str(d),disctotal='2',tracknumber=str(n),tracktotal=str(count),
                          musicbrainz_albumid=release,musicbrainz_trackid=rec))
            a.save()
    m.Image.new('RGB',(140,140),'green').save(root/'cover.png')
    z=m.INBOX/'Double.zip'

    def pack(prefix='',omit=None):
        with zipfile.ZipFile(z,'w') as archive:
            archive.write(root/'cover.png',prefix+'cover.png')
            for pos,p in files.items():
                if pos!=omit:
                    archive.write(p,prefix+p.name)
                    archive.writestr(prefix+p.stem+'.lrc',f'[00:01.00] {pos}')

    def prepare():
        job=dict(id='negative',name=z.name,stamp=m.stamp(z))
        m.prepare(job,job.update)

    for folders in [('A/CD 1','B/CD 2'),('Album/CD 1','Album/CD 3'),('CD 1','Disc 1')]:
        with zipfile.ZipFile(z,'w') as archive:
            for folder in folders:
                archive.write(files[1,1],folder+'/01.flac')
        reject(lambda:m.zip_discs(z),'2 dossiers')
    with zipfile.ZipFile(z,'w') as archive:
        for (d,n),p in files.items():
            stem=f'Album/CD {d}/{n:02}'
            archive.write(p,stem+'.flac')
            archive.writestr(stem+'.lrc',f'[00:01.00] {(d,n)}')
    extracted=root/'extracted'
    extracted.mkdir()
    m.unpack(z,extracted)
    assert len(m.flacs(extracted))==len(m.synced_lyrics(extracted,m.flacs(extracted)))==21
    assert len(m.source_layout(m.flacs(extracted)))==21
    pack(omit=(2,6))
    reject(prepare,'Disque 2')
    p=files[2,6]
    original=p.read_bytes()
    for field,v,reason in [('tracknumber','1','double'),('tracktotal','21','total'),
                           ('discnumber','','DISCNUMBER'),('disctotal','3','disques')]:
        a=FLAC(p)
        a[field]=v
        a.save()
        pack()
        reject(prepare,reason)
        p.write_bytes(original)
    pack()
    remote=dict(id=release,media=media)
    with patch('editions.remote',return_value=remote):
        tracks[0],tracks[1]=tracks[1],tracks[0]
        tracks[0]['position'],tracks[1]['position']=1,2
        reject(prepare,'2-01')
        tracks[0],tracks[1]=tracks[1],tracks[0]
        tracks[0]['position'],tracks[1]['position']=1,2
        assert z.exists() and not list(m.ARCHIVE.iterdir()) and not list(m.LIBRARY.iterdir())
        assert s.step()
        job,=s.jobs()
        assert job['status']=='review' and job['preview'],job['phase']
        rows=job['comparison']['rows']
        assert [r['file'] for r in rows]==[p.name for p in files.values()]
        assert m.enrich(job)['comparison']['rows']==rows

        def beets(src,tmp,dest,choice):
            for i,path in enumerate(m.flacs(src)):
                copy=dest/f'{i}.flac'
                shutil.copyfile(path,copy)
                edited=FLAC(copy)
                edited['genre']=' '
                edited['arranger']='Wrong'
                del edited['replaygain_track_gain']
                edited.save()
            (tmp/'distance.json').write_text(json.dumps(dict(release=choice,
                trackTags={str(i):dict(COMPOSER=f'Auteur {i}') for i in range(1,22)})))

        def swapped(src,tmp,dest,choice):
            beets(src,tmp,dest,choice)
            for path in m.flacs(dest):
                a=FLAC(path)
                d,n=m.position(a)
                if n==1:
                    a['discnumber']=str(3-d)
                    a['tracktotal']=str(6 if d==1 else 15)
                    a.save()

        with patch('pipeline.beet_import',swapped):
            s.save(job,status='queued',choice=release)
            assert s.step()
            failed,=s.jobs()
            assert failed['status']=='error' and 'inversée' in failed['phase'],failed['phase']
            assert z.exists()
        # Same album split into CD folders with continuous numbering and matching LRC.
        m.DELETE_ZIP=True
        with zipfile.ZipFile(z,'w') as archive:
            archive.write(root/'cover.png','Album/cover.png')
            archive.writestr('Provenance.txt','test')
            for i,((d,n),p) in enumerate(files.items(),1):
                copy=root/'continuous.flac'
                shutil.copyfile(p,copy)
                a=FLAC(copy)
                a['tracknumber']=str(i)
                a['tracktotal']='21'
                a.save()
                stem=f'Album/CD {d}/{i:02}. Titre {n}'
                archive.write(copy,stem+'.flac')
                archive.writestr(stem+'.lrc',f'[00:01.00] {(d,n)}')
        before=m.digest(z)
        assert s.step()
        job,=s.jobs()
        assert job['status']=='review' and job['reused']==21,job['phase']
        assert m.digest(z)==before and not z.with_suffix('').exists()
        assert m.enrich(job)['comparison']['rows']==job['comparison']['rows']
        prepared=m.STATE/'work'/job['id']/'flac'
        reject(lambda:m.retire_disc_zip(z,prepared,dict(job,stamp='changed')),'modifié')
        reject(lambda:m.retire_disc_zip(z,prepared,dict(job,count=20)),'différents')
        assert z.exists()
        assert m.retire_disc_zip(z,prepared,job) and not z.exists()
        folder,=(m.STATE/'trash').glob('*/manifest.json')
        assert m.digest(folder.parent/'0')==before
        import discarded
        discarded.restore(folder.parent,json.loads(folder.read_text()),lambda msg:None,lambda *a,**kw:None)
        assert m.digest(z)==before
        m.DELETE_ZIP=False
        pack('Album/')
        with patch('pipeline.beet_import',beets):
            s.scan()
            job,=s.jobs()
            s.save(job,status='queued',choice=release)
            assert s.step()
        job,=s.jobs()
        assert job['status']=='review' and job['reused']==21,job['phase']
    rel=Path(job['artist'])/job['album']
    assert str(rel)==job['plannedPath']=='L’Orbite Test/Deux lunes de papier (2006)'
    dest=m.LIBRARY/rel
    dest.mkdir(parents=True)
    reject(lambda:m.publish(job,job.update),'déjà présent')
    assert not (m.ARCHIVE/rel).exists() and z.exists()
    dest.rmdir()
    rename=organize.rename

    def race(src,target):
        if target==dest:
            dest.mkdir()
        rename(src,target)

    with patch('organize.rename',race):
        reject(lambda:m.publish(job,job.update),'File exists')
    assert not (m.ARCHIVE/rel).exists() and dest.exists() and z.exists()
    dest.rmdir()
    s.save(job,status='queued_publish')
    with patch('library_ui._resume'),patch('jelly.notify') as notify:
        assert s.step()
        job,=s.jobs()
        assert job['status']=='done',job['phase']
        notify.assert_called_once_with(sorted(dest.glob('*.opus')),'Created')
    album,=lib.albums.values()
    assert len(album['files'])==42
    gains=set()
    for i,(d,n) in enumerate(files,1):
        name=f'{d}-{n:02} - Titre {n}'
        master=FLAC(m.ARCHIVE/rel/(name+'.flac'))
        op=OggOpus(dest/(name+'.opus'))
        gains.add(op['replaygain_album_gain'][0])
        assert master['replaygain_track_gain']==['-2 dB']
        assert master.pictures and op['metadata_block_picture']
        for a in (master,op):
            assert m.position(a)==(d,n) and a['composer']==[f'Auteur {i}']
            assert a['genre']==['Jazz','Soul'] and a['arranger']==['A','B']
            assert a['syncedlyrics']==[f'[00:01.00] {(d,n)}']
    assert len(gains)==1
    print('ZIP 15+6, aperçu, réanalyse, collisions, ReplayGain, paroles, index et Jellyfin OK')
