from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import patch
import uuid, zipfile
from mutagen.flac import FLAC
import pipeline as m
import session_fixture
import server as s

with TemporaryDirectory() as tmp:
    t=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,t/k)
        (t/k).mkdir()
    s.delay=0
    s.init()
    m.DELETE_ZIP=True
    m.AUTO=False
    src=t/'01.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=600:duration=5',src])
    a=FLAC(src)
    a.update({'title':'Intro','artist':'Test','album':'Exemple','tracknumber':'1','tracktotal':'1',
              'musicbrainz_trackid':str(uuid.uuid4()),'musicbrainz_albumid':str(uuid.uuid4())})
    a.save()
    z=m.INBOX/'Essai.zip'
    with zipfile.ZipFile(z,'w',compression=zipfile.ZIP_DEFLATED) as f:
        f.write(src,'album/01.flac')
        f.writestr('album/info.cue',b'album')
        f.writestr('__MACOSX/._01.flac',b'meta')
    s.scan()
    with patch.object(m,'identify',side_effect=ValueError('indisponible')):
        s.step()
    j=s.jobs()[0]
    assert z.exists() and j['status']=='error' and not j.get('zipRemoved')
    assert not (m.INBOX/'Essai').exists()
    s.save(j,status='queued')
    s.step()
    assert not z.exists() and s.jobs()[0]['zipRemoved']
    assert (m.INBOX/'Essai/01.flac').read_bytes()==src.read_bytes()
    assert (m.INBOX/'Essai/info.cue').read_bytes()==b'album'
    assert len(s.jobs())==1 and s.jobs()[0]['status']=='review',s.jobs()
    print('ZIP vérifié retiré, dossier complet, reprise après panne OK')
    for name in ['broken','unsafe','invalid','exists','multiple','crc']:
        z=m.INBOX/(name+'.zip')
        with zipfile.ZipFile(z,'w') as f:
            if name=='broken': f.writestr('bad.flac',b'bad')
            elif name=='unsafe': f.writestr('../bad.flac',b'bad')
            else: f.write(src,'album/01.flac')
            if name=='invalid': f.writestr('unexpected.bin',b'data')
            if name=='exists': (m.INBOX/name).mkdir()
            if name=='multiple': f.write(src,'other/02.flac')
        if name=='crc':
            z.write_bytes(z.read_bytes().replace(b'fLaC',b'flac',1))
        s.scan()
        s.step()
        assert z.exists() and s.jobs()[0]['status']=='error',name
    print('Conservation des ZIP en erreur OK')

with TemporaryDirectory() as tmp:
    t=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,t/k)
        (t/k).mkdir()
    s.init()
    m.DELETE_ZIP=m.CLEAN=True
    m.AUTO=False
    src=t/'01.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=600:duration=5',src])
    tags=FLAC(src)
    tags.update({'title':'Intro','artist':'Test','album':'Zip','tracknumber':'1','tracktotal':'1',
                 'musicbrainz_trackid':str(uuid.uuid4()),'musicbrainz_albumid':str(uuid.uuid4())})
    tags.save()
    m.Image.new('RGB',(140,140),'green').save(t/'cover.png')
    m.Image.new('RGB',(140,140),'blue').save(t/'back.jpg')
    with zipfile.ZipFile(m.INBOX/'Demo.zip','w') as f:
        for name in ['01.flac','cover.png','back.jpg']:
            f.write(t/name,'Album/'+name)
        f.writestr('Album/notes.txt','test')
        f.writestr('Album/01.lrc','[00:02.00] Essai')
        f.writestr('Album/autre.lrc','sans piste')
    assert s.step()
    job=s.jobs()[0]
    assert job['status']=='review' and job['zipRemoved']
    folder=m.INBOX/'Demo'
    (folder/'new.txt').write_text('added')
    try:
        m.publish(job,lambda **kw: None)
        raise AssertionError('Modified source accepted')
    except ValueError:
        assert (folder/'01.flac').exists() and (folder/'new.txt').exists()
    (folder/'new.txt').unlink()
    with patch.object(m,'matches',return_value=False):
        try:
            m.publish(job,lambda **kw: None)
            raise AssertionError('Unverified archive accepted')
        except ValueError:
            assert (folder/'01.flac').exists() and (folder/'notes.txt').exists()
    s.save(job,status='queued_publish')
    assert s.step()
    assert s.jobs()[0]['status']=='done',s.jobs()[0]['phase']
    assert not folder.exists() and not list(m.INBOX.iterdir())
    master=next(m.ARCHIVE.rglob('*.flac'))
    assert FLAC(master).pictures[0].data==(t/'cover.png').read_bytes()
    assert not (master.parent/'cover.png').exists()
    assert (master.parent/'back.jpg').read_bytes()==(t/'back.jpg').read_bytes()
    assert len(list(m.LIBRARY.rglob('*.opus')))==1
    print('ZIP intégralement nettoyé après contrôle, pochette intégrée et autre image conservée OK')

    from mutagen.oggopus import OggOpus
    assert FLAC(master)['syncedlyrics']==['[00:02.00] Essai']
    assert OggOpus(next(m.LIBRARY.rglob('*.opus')))['syncedlyrics']==['[00:02.00] Essai']
    assert (master.parent/'01.lrc').read_text()=='[00:02.00] Essai'
    assert (master.parent/'autre.lrc').read_text()=='sans piste'
    print('Paroles LRC associées au FLAC et à l’Opus, fichiers originaux conservés OK')

    import listen_lyrics
    with s.app.app_context():
        for path in (master,next(m.LIBRARY.rglob('*.opus'))):
            assert not path.with_suffix('.lrc').exists()
            assert listen_lyrics.response(path)[0].json==dict(lines=[dict(ms=2000,text='Essai')])
        master.with_suffix('.lrc').write_text('[00:01] Priorité')
        assert listen_lyrics.response(master)[0].json['lines'][0]['ms']==1000
