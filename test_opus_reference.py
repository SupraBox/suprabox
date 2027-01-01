"""One-way release transfer on synthetic media. No external provider."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import uuid

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import catalog
import corrections
import library_ui as lib
import maintenance
import pipeline as m
import trash


class OpusReference(unittest.TestCase):
    def test_missing_total(self):
        self.test_roundtrip(missing=True)

    def test_roundtrip(self,missing=False):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base=Path(tmp.name).resolve()
        for ctx in (patch.multiple(m, STATE=base, ARCHIVE=base/'archive', LIBRARY=base/'library'),
                    patch.multiple(lib, state=dict(busy=False), data=dict(files={}), albums={}, plan=None),
                    patch('acoustic.check', return_value=('ok',100))):
            ctx.start()
            self.addCleanup(ctx.stop)
        release=str(uuid.uuid4())
        m.ARCHIVE.mkdir()
        m.LIBRARY.mkdir()
        rows=[]
        recs={}
        for i in range(1,35):
            flac=m.ARCHIVE/f'{i}.flac'
            opus=m.LIBRARY/f'{i}.opus'
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=f={300+i}:d=0.2',flac,opus])
            recs[str(i)]=str(uuid.uuid4())
            for path,root,a in ((flac,'archive',FLAC(flac)),(opus,'library',OggOpus(opus))):
                a.update(dict(title=f'Song {i}',artist='Test',album='Album',tracknumber=str(i),tracktotal='34'))
                if missing and root=='archive':
                    del a['tracktotal']
                if root=='library':
                    a.update(dict(musicbrainz_albumid=release,musicbrainz_trackid=recs[str(i)]))
                a.save()
                rows.append(dict(catalog.read(path,root,path.name,catalog.stamp(path)),fp=f'fixture-{i}'))
        album,=catalog.groups(rows).values()
        self.assertEqual(maintenance.opus_reference(album),release)
        self.assertFalse(maintenance.opus_reference(dict(album, evidence=dict(album['evidence'],ok=33))))
        if missing:
            self.assertIn('Total de pistes non renseigné',album['positionIssue'])
            self.assertFalse(album['audioVersion'])
            self.assertTrue(album['issue'])
            for index,changes in [(0,dict(n=35)),(0,dict(n=2)),(0,dict(total=33)),(1,dict(total=0))]:
                with patch.dict(album['files'][index],changes):
                    self.assertFalse(maintenance.opus_reference(album))
            self.assertIn('numéro 2 absent',catalog.layout_issue([dict(disc=1,discs=1,total=0,n=i) for i in [1,3]]))
        else:
            self.assertFalse(maintenance.opus_reference(dict(album,positionIssue='ambiguous')))
        with patch.dict(album['files'][0],release=release):
            self.assertFalse(maintenance.opus_reference(album))
        with patch.dict(album['files'][1],release=str(uuid.uuid4())):
            self.assertFalse(maintenance.opus_reference(album))
        lib.albums[album['id']]=album
        request=dict(version=trash.version(album),release=release)
        before={catalog.checked(f):m.digest(catalog.checked(f)) for f in rows}
        def identify(inputs,work,files,choice):
            self.assertEqual(choice,release)
            dest=work/'tags'
            dest.mkdir()
            for source in files:
                output=dest/source.name
                shutil.copyfile(source,output)
                tags=FLAC(output)
                tags['tracktotal']='34'
                tags.update(dict(musicbrainz_albumid=release,musicbrainz_trackid=recs[tags['tracknumber'][0]]))
                tags.save()
            (work/'distance.json').write_text(json.dumps(dict(release=release,albumTags={},trackTags={k:{} for k in recs})))
            return dest,release
        with patch.object(m,'identify',side_effect=identify) as lookup:
            lib.execute('retag',album['id'],dict(request,version='stale'))
            lookup.assert_not_called()
            lib.execute('retag',album['id'],request)
            lookup.assert_called_once()
        plan=lib.plan
        self.assertIsNotNone(plan,lib.state)
        self.assertEqual(plan['kind'],'retag')
        self.assertEqual(len(plan['items']),34)
        self.assertTrue(all(m.digest(p)==digest for p,digest in before.items()))
        with patch.dict(plan['opusReferences'][0],stamp=[]), self.assertRaises(ValueError):
            maintenance.publish(plan)
        with patch.object(lib,'refresh_tags'), patch.object(lib,'notify_changes') as notify:
            lib.execute('publish',plan['id'],None)
            notify.assert_not_called()
        self.assertIsNone(lib.plan,lib.state)
        for p,digest in before.items():
            if p.suffix=='.opus':
                self.assertEqual(m.digest(p),digest)
            else:
                self.assertEqual(FLAC(p)['tracktotal'],['34'])
                self.assertEqual(FLAC(p)['musicbrainz_albumid'],[release])
        job=json.loads((m.STATE/'corrections'/plan['id']/'journal.json').read_text())
        self.assertEqual(len(job['items']),34)
        corrections.restore(job)
        self.assertTrue(all(m.digest(p)==digest for p,digest in before.items()))
