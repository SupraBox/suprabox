"""Simulate ZIP delivery, manual metadata changes and interrupted refresh."""
import os, tempfile, uuid, zipfile, subprocess
from pathlib import Path
from unittest.mock import patch
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import pipeline as m
import session_fixture
import server as s


def packets(path):
    return subprocess.check_output(['ffmpeg','-loglevel','error','-i',path,'-map','0:a:0',
                                    '-c','copy','-f','hash','-hash','sha256','-'])


with tempfile.TemporaryDirectory() as tmp:
    t=Path(tmp)
    for k in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
        setattr(m,k,t/k)
        (t/k).mkdir()
    s.delay=180
    s.password=uuid.uuid4().hex.encode()
    s.init()
    client=s.app.test_client()
    auth=('admin',s.password.decode())
    m.AUTO=False
    def job():
        return client.get('/api',auth=auth).json['jobs'][0]
    def retry():
        r=client.post('/action/retry/'+job()['id'],auth=auth,headers={'X-SupraBox':s.token})
        assert r.status_code==204 and job()['status']=='queued'
    release=str(uuid.uuid4())
    z=m.INBOX/'Metal test.ZIP'
    def pack(title, freq=300):
        with zipfile.ZipFile(z,'w',compression=zipfile.ZIP_DEFLATED) as f:
            for i,hz in enumerate((220,freq),1):
                p=t/f'{i}.flac'
                m.run(['ffmpeg','-y','-loglevel','error','-f','lavfi','-i',f'sine=frequency={hz}:duration=5','-ac','2',p])
                tags=FLAC(p)
                tags.update({'title':title+str(i),'tracknumber':str(i),'tracktotal':'2','album':'Demo',
                             'artist':'Studio','musicbrainz_albumid':release,'musicbrainz_trackid':str(uuid.uuid4())})
                tags.save()
                f.write(p,'Album/'+p.name)
            f.writestr('__MACOSX/Album/._1.flac',b'meta')
            f.writestr('Album/.DS_Store',b'test')
            f.writestr('Album/disc.cue',b'')
    z.write_bytes(b'PK')
    assert not s.step() and job()['status']=='waiting'
    initial_id=job()['id']
    pack('Test')
    assert s.step() and job()['status']=='review' and job()['id']==initial_id
    assert job()['reused']==0
    opus=Path(job()['opusPath'])
    before=[packets(p) for p in sorted(opus.glob('*.opus'))]
    def check_encode(fn,expected):
        with patch.object(m,'run',wraps=m.run) as record:
            fn()
        calls=[c for c in record.call_args_list if 'libopus' in c.args[0]]
        assert len(calls)==expected,calls
        assert job()['status']=='review',job()
    retry()
    check_encode(s.step,0)
    print('ZIP complet sans stabilisation + réanalyse immédiate sans encodage OK')
    pack('Nouveau titre')
    check_encode(s.step,0)
    assert job()['reused']==2
    assert [packets(p) for p in sorted(opus.glob('*.opus'))]==before
    assert [OggOpus(p)['title'][0] for p in sorted(opus.glob('*.opus'))]==['Nouveau titre1','Nouveau titre2']
    print('Nouveaux titres et paquets audio identiques sur les deux Opus OK')
    pack('Nouveau titre',441)
    check_encode(s.step,1)
    assert job()['reused']==1
    print('Une piste audio remplacée, une seule reconversion OK')
    old=[m.digest(p) for p in sorted(opus.glob('*.opus'))]
    retry()
    with patch.object(m,'identify',side_effect=ValueError('Indisponible')):
        s.step()
    assert job()['status']=='error' and [m.digest(p) for p in sorted(opus.glob('*.opus'))]==old
    retry()
    check_encode(s.step,0)
    print('Ancienne préparation intacte après indisponibilité, réutilisation OK')
    next(opus.glob('*.opus')).write_bytes(b'broken')
    retry()
    check_encode(s.step,1)
    m.KBPS=192
    retry()
    check_encode(s.step,2)
    assert z.exists()
    print('Cache corrompu et changement de débit correctement traités')
