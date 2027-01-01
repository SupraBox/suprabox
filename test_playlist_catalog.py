"""Only synthetic local media, no user library or profile data."""
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import catalog
import library_ui as lib
import pipeline as m
from playlist_catalog import tracks
from mutagen.oggopus import OggOpus
from mutagen.flac import FLAC


with tempfile.TemporaryDirectory() as tmp:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        setattr(m,name,Path(tmp)/name)
        getattr(m,name).mkdir()
    release=str(uuid4())
    recording=str(uuid4())

    def fixture(root,disc,ext):
        p=root/('disc'+str(disc)+'.'+ext)
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','anullsrc=d=2',p])
        tags=OggOpus(p) if ext=='opus' else FLAC(p)
        tags.update(artist='Soliste',albumartist='Collectif',album='Essai',title='Titre',
                    discnumber=str(disc),tracknumber='1',date='2026',musicbrainz_albumid=release,
                    musicbrainz_trackid=recording if disc==1 else str(uuid4()))
        if ext=='opus':
            tags.update(genre=['Hip Hop; RAP','Métal','rap'],originaldate='2001-02-01',explicit='yes')
        tags.save()
        return p

    opus=fixture(m.LIBRARY,1,'opus')
    flac=fixture(m.ARCHIVE,1,'flac')
    second=fixture(m.LIBRARY,2,'opus')
    lib.refresh()
    oid=catalog.key('library/'+opus.name)
    fid=catalog.key('archive/'+flac.name)
    sid=catalog.key('library/'+second.name)
    before=lib.data['files'][oid]
    added=before['added']
    for field in ('genres','trackArtist','originalYear','explicit'):
        before.pop(field)
    lib.refresh()
    assert lib.data['files'][oid]['added']==added
    with patch.object(catalog,'read',side_effect=AssertionError('Relecture des tags')):
        result={t['fileId']:t for t in tracks()}
    assert set(result)=={oid,sid},result
    t=result[oid]
    assert t['artist']=='Soliste' and t['recordingId']==recording and t['releaseId']==release
    assert t['genres']==['hip-hop','metal','rap'] and t['originalYear']==2001 and t['explicit'] is True
    assert t['energy'] is t['bpm'] is None and not t['traits'] and t['durationMs']==2000
    assert not {'rel','path','familyApproved','plays','profiles'}.intersection(t)
    assert tracks([])==[]
    restricted,=tracks([fid])
    assert restricted['fileId']==fid and restricted['originalYear'] is restricted['explicit'] is None
    assert not restricted['genres']
    album,=lib.albums.values()
    master=next(f for f in album['files'] if f['id']==fid)
    with patch.dict(master,recording=str(uuid4())):
        assert len(tracks())==3
    with patch.dict(master,row=oid,disc=3),patch.dict(next(f for f in album['files'] if f['id']==oid),row=oid):
        assert len(tracks())==2
    with patch('playlist_catalog.os.access',return_value=False):
        assert not tracks()
    second.unlink()
    second.symlink_to(opus)
    assert not tracks([sid])
    opus.write_bytes(b'changed')
    fallback,=tracks()
    assert fallback['fileId']==fid
    print('Catalogue playlists, permissions, formats, métadonnées et fichiers obsolètes OK')
