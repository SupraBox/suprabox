import base64
from io import BytesIO
import os
from tempfile import TemporaryDirectory
from pathlib import Path
import uuid
import zipfile
import session_fixture
import server as s
import pipeline as m
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus


def test():
    with TemporaryDirectory() as temp:
        t=Path(temp)
        for key in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
            setattr(m,key,t/key)
            (t/key).mkdir()
        m.TARGET='direct'
        m.CLEAN=True
        m.AUTO=False
        s.password=os.urandom(24).hex().encode()
        s.delay=0
        s.init()
        client=s.app.test_client()
        assert client.get('/').status_code==401
        auth=('admin',s.password.decode())
        for path in ('/', '/dashboard', '/traitement'):
            body=client.get(path,auth=auth).text
            assert ('/static/app.js' if path=='/traitement' else '/static/dashboard.js') in body
            assert 'href="/traitement"' in body
            assert 'player.js' in client.get(path,auth=auth,headers={'Accept':'text/html'}).text
        assert client.get('/static/app.js',auth=auth).status_code==200
        assert client.post('/action/scan/all',auth=auth).status_code==403
        def status():
            return client.get('/api',auth=auth).json
        def action(name,j):
            return client.post('/action/'+name+'/'+j['id'],auth=auth,headers={'X-SupraBox':status()['token']}).status_code
        print('Authentification, interface et contrôle des requêtes OK')
        d=m.INBOX/'exemple'
        d.mkdir()
        p=d/'chanson.flac'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=340:duration=5','-ac','2',p])
        a=FLAC(p)
        a.update({'artist':'Artiste','title':'Été','album':'Exemple','tracknumber':'1','tracktotal':'1',
                  'musicbrainz_albumid':str(uuid.uuid4()),'musicbrainz_trackid':str(uuid.uuid4())})
        a.update({'merchant':'Shop','www':'vendor','rating':'4','asin':'test','source':'store',
                  'date':'2020-06-01','originaldate':'2001-01-01','originalyear':'2020',
                  'album artist':'Artiste','artistsort':'Artiste','lyrics':'[00:02] test',
                  'totaltracks':'1','isrc':['a;a','b']})
        a.save()
        m.Image.new('RGB',(250,100),'green').save(d/'cover.png')
        s.delay=180
        s.scan()
        initial=status()['jobs'][0]['id']
        (d/'notes.txt').write_text('test')
        s.scan()
        assert len(s.jobs())==1 and s.jobs()[0]['id']==initial and s.jobs()[0]['changes']==1
        (d/'notes.txt').unlink()
        s.scan()
        s.delay=0
        s.step()
        j=status()['jobs'][0]
        assert j['status']=='review',j
        assert not list(m.LIBRARY.iterdir()) and p.exists()
        assert j['comparison']['score'] is None
        assert j['comparison']['rows'][0]['source']['title']=='Été'
        assert j['preview']
        path='/cover/'+j['id']
        assert client.get(path).status_code==401
        assert client.get(path,auth=auth).data.startswith(bytes.fromhex('ffd8'))
        assert action('compare',j)==204
        s.step()
        assert status()['jobs'][0]['comparison']==j['comparison']
        print('Pochette protégée et comparaison sans score inventé OK')
        assert action('publish',j)==204
        assert action('publish',j)==409
        # Finish fingerprinting before mutating the Opus and removing the test volume.
        from unittest.mock import patch
        with patch.object(s.lib,'_resume',s.lib._finish_import):
            s.step()
        j=status()['jobs'][0]
        assert j['status']=='done',j
        assert not p.exists() and (d/'cover.png').exists()
        op=next(m.LIBRARY.rglob('*.opus'))
        opus=OggOpus(op)
        master=FLAC(next(m.ARCHIVE.rglob('*.flac')))
        assert master.pictures[0].data==(d/'cover.png').read_bytes()
        for audio in [master,opus]:
            assert audio['originalyear']==['2001'] and audio['date']==['2020-06-01']
            assert audio['albumartist']==['Artiste'] and audio['lyrics']==['[00:02] test']
            assert audio['isrc']==['a','b']
            assert not set(audio.keys()) & {'merchant','www','asin','rating','source','album artist','artistsort','totaltracks'}
        assert len(opus['metadata_block_picture'])==1
        pic=m.Picture(base64.b64decode(opus['metadata_block_picture'][0]))
        with m.Image.open(BytesIO(pic.data)) as im:
            assert im.size==(1200,1200) and im.format=='JPEG'
            assert im.getpixel((0,0))==(0,0,0) and im.getpixel((600,600))[1]>120
        print('Pochette FLAC intacte, JPEG Opus 1200, tags et année OK')
        print('Validation manuelle, pochette, nettoyage contrôlé OK')
        target=op.parent
        op.write_bytes(b'changed')
        try:
            m.place(m.LIBRARY,target.relative_to(m.LIBRARY),s.jobs()[0],'opus')
            raise AssertionError('Refus attendu')
        except ValueError:
            assert op.read_bytes()==b'changed'
        z=m.INBOX/'bad.zip'
        with zipfile.ZipFile(z,'w') as f: f.writestr('../outside.flac',b'x')
        s.scan()
        s.step()
        assert status()['jobs'][0]['status']=='error' and z.exists()
        route='/action/choose/'+status()['jobs'][0]['id']
        headers={'X-SupraBox':status()['token']}
        assert client.post(route,auth=auth,headers=headers,data={'release':'invalid'}).status_code==400
        choice=str(uuid.uuid4())
        assert client.post(route,auth=auth,headers=headers,data={'release':'https://musicbrainz.org/release/'+choice}).status_code==204
        assert s.jobs()[0]['choice']==choice and s.jobs()[0]['status']=='queued'
        print('Stabilisation sans doublons et sélection de parution OK')
        print('Refus de remplacement et de chemin dangereux OK')

if __name__=='__main__': test()
