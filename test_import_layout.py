"""Offline publication paths, frozen previews and collisions on both volumes."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import uuid
import zipfile

from mutagen.flac import FLAC
import duplicates
import library_ui as lib
import pipeline as m
import preferences
import session_fixture
import server as s


def reject(fn,reason):
    try:
        fn()
    except ValueError as exc:
        assert reason in str(exc),exc
    else:
        raise AssertionError(reason)


with TemporaryDirectory() as tmp:
    root=Path(tmp)
    for name in ('STATE','INBOX','LIBRARY','ARCHIVE','EXPORT'):
        base=root/name
        base.mkdir()
        setattr(m,name,base)
    s.password=b'test'
    s.init()
    cli=s.app.test_client()
    m.AUTO=m.CLEAN=m.DELETE_ZIP=False
    m.TARGET='direct'
    p=root/'01.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=300:duration=2',p])
    a=FLAC(p)
    release=str(uuid.uuid4())
    a.update(dict(albumartist='A/B',artist='Guest',title='One',album='Demo',
                  musicbrainz_albumcomment='remastered',tracknumber='1',tracktotal='1',
                  musicbrainz_albumid=release,musicbrainz_trackid=str(uuid.uuid4())))
    def pack():
        a.save()
        with zipfile.ZipFile(m.INBOX/'Demo.zip','w') as archive:
            archive.write(p,p.name)

    def layout(mode):
        preferences.overrides['FOLDER_LAYOUT']=mode

    def job():
        row,=s.jobs()
        return row

    def retry():
        s.save(job(),status='queued',manual=True)
        assert s.step()
        return job()

    layout('year')
    pack()
    assert s.step() and job()['status']=='error' and 'Année' in job()['phase']
    layout('album')
    assert retry()['plannedPath']=='A_B/Demo (Remastered)'
    a['date']='2017-09-10'
    pack()
    assert s.step()
    m.AUTO=True
    for mode,name in [('artist_year','A_B - Demo (Remastered) (2017)'),
                      ('artist_prefix','A_B - 2017 - Demo (Remastered)'),
                      ('year','Demo (Remastered) (2017)'),('prefix','2017 - Demo (Remastered)')]:
        layout(mode)
        j=retry()
        assert j['reused']==1 and j['status']=='review'
        assert j['plannedPath']=='A_B/'+name
        public,=cli.get('/api',auth=('admin','test')).json['jobs']
        assert public['plannedPath']==j['plannedPath']
    layout('album')
    rel=Path(j['plannedPath'])
    occupied=m.LIBRARY/rel
    occupied.mkdir(parents=True)
    (occupied/'old.txt').write_text('keep')
    s.save(j,status='queued_publish')
    assert s.step() and job()['status']=='error' and 'déjà présent' in job()['phase']
    assert not (m.ARCHIVE/rel).exists() and (occupied/'old.txt').read_text()=='keep'
    layout('prefix')
    j=retry()
    assert j['plannedPath']==f'{rel} [{release[:8]}]' and j['status']=='review'
    blocked=m.ARCHIVE/j['plannedPath']
    blocked.mkdir(parents=True)
    j=retry()
    assert j['plannedPath']==f"{rel} [{j['id'][:12]}]"
    last=m.LIBRARY/j['plannedPath']
    last.mkdir()
    reject(lambda:duplicates.destination(j),'Aucune destination')
    last.rmdir()
    blocked.rmdir()
    layout('year')
    s.save(j,status='queued_publish')
    with patch('library_ui._resume'),patch('jelly.notify'):
        assert s.step() and job()['status']=='done',job()['phase']
    for base,ext in ((m.LIBRARY,'opus'),(m.ARCHIVE,'flac')):
        assert (base/j['plannedPath']/('01 - One.'+ext)).is_file()
    assert (occupied/'old.txt').read_text()=='keep'
    assert all(Path(f['rel']).parent==Path(j['plannedPath']) for f in lib.data['files'].values())
    assert m.publication_path(dict(artist='Old',album='Original (2001)'))==Path('Old/Original (2001)')
    reject(lambda:m.publication_path(dict(j,publishedFolder='../bad')),'invalide')
    reject(lambda:m.publication_path(dict(j,publishedFolder='other')),'modifiée')
    (m.ARCHIVE/'Link').symlink_to(m.LIBRARY)
    reject(lambda:duplicates.destination(dict(j,artist='Link')),'symbolique')
    print('Prévisualisation, année absente, réanalyse, chemins figés, collisions et index OK')
