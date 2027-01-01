import os, zipfile, shutil
import pipeline as m
from pathlib import Path
from mutagen.flac import FLAC
from tempfile import TemporaryDirectory
import uuid
from unittest.mock import patch


def test():
    assert m.edition_title('Essai','remastered')=='Essai (Remastered)'
    for name in ['Essai (Remastered)','Essai [REMASTERED]','Essai (2020 Remaster)','Essai (Remastered 2020)']:
        assert m.edition_title(name,'remastered')==name
    assert m.edition_title('Essai','')=='Essai'
    assert m.edition_title('Essai','(Deluxe Edition)')=='Essai (Deluxe Edition)'
    assert m.edition_title('Essai','BBC / DVD')=='Essai (BBC / DVD)'
    with TemporaryDirectory() as temp:
        t=Path(temp)
        for key in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
            setattr(m,key,t/key)
            (t/key).mkdir()
        for target,destination in [('direct',m.LIBRARY),('lidarr',m.EXPORT)]:
            with patch.object(m,'TARGET',target):
                for denied in (m.ARCHIVE,destination):
                    with patch.object(m.os,'access',side_effect=lambda path,mode:path!=denied):
                        assert not m.publication_writable()
                        try:
                            m.publish({},lambda **kw:None)
                            raise AssertionError('Publication sur une destination protégée')
                        except ValueError as exc:
                            assert 'archive FLAC' in str(exc)
                assert m.publication_writable()
        d=t/'demo'
        d.mkdir()
        release=str(uuid.uuid4())
        for i in [1,2]:
            p=d/f'{i}.flac'
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=frequency={220*i}:duration=5','-ac','2',p])
            a=FLAC(p)
            a.update({'artist':'Studio','title':f'Test {i}','album':'Essai','tracknumber':str(i),
                      'musicbrainz_albumcomment':'remastered','date':'2020','tracktotal':'2','musicbrainz_albumid':release,'musicbrainz_trackid':str(uuid.uuid4())})
            a.save()
        other=t/'reverse'
        other.mkdir()
        for i in [1,2]:
            shutil.copyfile(d/f'{i}.flac',other/f'{3-i}.flac')
        report=t/'distance.json'
        report.write_text('{"release":"'+release+'","distance":0.07,"tracks":{"1.flac":0.12,"2.flac":0.01}}')
        result=m.comparison(m.flacs(d),m.flacs(other),release,report)
        assert [x['score'] for x in result['rows']]==[88,99] and result['score']==93
        assert all(x['source']['title']==x['output']['title'] for x in result['rows'])
        print('Pistes en ordre inversé OK')
        z=m.INBOX/'Demo.zip'
        with zipfile.ZipFile(z,'w') as f:
            for p in d.iterdir(): f.write(p,p.name)
        job=dict(name=z.name,stamp=m.stamp(z),id='test')
        def save(**fields):
            job.update(fields)
            print(job.get('phase'))
        m.prepare(job,save)
        assert job['release']==release
        print('Contrôle album OK',job['encoded'])
        if hasattr(m,'publish'):
            m.TARGET='direct'
            m.CLEAN=False
            m.publish(job,save)
            assert len(list(m.LIBRARY.rglob('*.opus')))==2 and len(list(m.ARCHIVE.rglob('*.flac')))==2 and z.exists()
            for base,ext,reader in [(m.ARCHIVE,'flac',FLAC),(m.LIBRARY,'opus',m.OggOpus)]:
                for f in base.rglob('*.'+ext):
                    assert f.parent.name=='Essai (Remastered)'
                    tags=reader(f)
                    assert f.stem==f"{int(tags['tracknumber'][0]):02} - {tags['title'][0]}"
                    assert tags['album']==['Essai (Remastered)']
                    assert tags['title'][0] in ('Test 1','Test 2')
            assert FLAC(d/'1.flac')['album']==['Essai']
            print('Publication des deux formats et mention édition OK')
if __name__=='__main__': test()
