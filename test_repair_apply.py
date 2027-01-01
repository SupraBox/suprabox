"""Synthetic album, correction history, partial failure and concurrent writers."""
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch
import unittest
from mutagen import MutagenError

import backups
import corrections
import pipeline as m
import repair_apply as repair


class Repair(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        for key in ('STATE','ARCHIVE','LIBRARY'):
            folder=self.root/key
            folder.mkdir()
            change=patch.object(m,key,folder)
            change.start()
            self.addCleanup(change.stop)
        target=patch.object(m,'TARGET','direct')
        target.start()
        self.addCleanup(target.stop)
        self.mapping={}
        self.original={}
        for path,reader in [(m.ARCHIVE/'a.flac',m.FLAC),(m.LIBRARY/'a.opus',m.OggOpus)]:
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=440:duration=1',path])
            path.chmod(0o640)
            self.original[path]=path.read_bytes()
            new=self.root/path.name
            new.write_bytes(self.original[path])
            audio=reader(new)
            audio['title']='Réparé'
            audio.save()
            self.mapping[path]=new
        self.first,self.second=self.mapping

    def test_roundtrip(self):
        messages=[]
        key=repair.apply(self.mapping,messages.append)
        self.assertTrue(messages)
        folder=corrections.folder()/key
        job=json.loads((folder/'journal.json').read_text())
        self.assertEqual(job['status'],'applied')
        self.assertEqual(job['items'][0]['updates']['title'],['Réparé'])
        self.assertTrue(list(backups.records()))
        for i,(path,new) in enumerate(self.mapping.items()):
            self.assertEqual(path.read_bytes(),new.read_bytes())
            self.assertEqual(path.stat().st_mode & 0o777,0o640)
            self.assertEqual((folder/str(i)).read_bytes(),self.original[path])
        corrections.restore(job)
        self.assertEqual(job['status'],'restored')
        self.check_originals()

    def check_originals(self):
        for path,content in self.original.items():
            self.assertEqual(path.read_bytes(),content)
            self.assertFalse(list(path.parent.glob('.repair-*')))

    def test_second_write_fails(self):
        link=os.link
        def fail(src,dst,**kw):
            if dst==self.second and src.name=='new':
                raise OSError('disk error')
            return link(src,dst,**kw)
        with patch.object(os,'link',fail),self.assertRaises(OSError):
            repair.apply(self.mapping,print)
        self.check_originals()

    def test_concurrent_source(self):
        def edit(message):
            if message.startswith('Remplacement') and message.endswith('2/2'):
                self.second.write_bytes(b'external')
        with self.assertRaises(ValueError):
            repair.apply(self.mapping,edit)
        self.assertEqual(self.first.read_bytes(),self.original[self.first])
        self.assertEqual(self.second.read_bytes(),b'external')

    def test_race_at_install(self):
        link=os.link
        def race(src,dst,**kw):
            if dst==self.second and src.name=='new':
                dst.write_bytes(b'external')
            return link(src,dst,**kw)
        with patch.object(os,'link',race),self.assertRaisesRegex(ValueError,'Sauvegarde conservée'):
            repair.apply(self.mapping,print)
        self.assertEqual(self.first.read_bytes(),self.original[self.first])
        self.assertEqual(self.second.read_bytes(),b'external')
        journal,=corrections.folder().glob('*/journal.json')
        self.assertEqual((journal.parent/'1').read_bytes(),self.original[self.second])

    def test_prepared_changed(self):
        def edit(message):
            self.mapping[self.second].write_bytes(b'changed')
        with self.assertRaises(ValueError):
            repair.apply(self.mapping,edit)
        self.check_originals()

    def test_no_links(self):
        with patch.object(os,'link',side_effect=OSError('unsupported')),self.assertRaises(OSError):
            repair.apply(self.mapping,print)
        self.check_originals()

    def test_concurrent_rollback(self):
        def edit(message):
            if message.startswith('Remplacement') and message.endswith('2/2'):
                self.first.write_bytes(b'external')
                raise OSError('stop')
        with self.assertRaisesRegex(ValueError,'Sauvegarde conservée'):
            repair.apply(self.mapping,edit)
        self.assertEqual(self.first.read_bytes(),b'external')
        self.assertEqual(self.second.read_bytes(),self.original[self.second])
        journal,=corrections.folder().glob('*/journal.json')
        self.assertEqual(json.loads(journal.read_text())['status'],'applying')
        self.assertEqual((journal.parent/'0').read_bytes(),self.original[self.first])

    def test_restore_refuses_conflict(self):
        key=repair.apply(self.mapping,print)
        job=json.loads((corrections.folder()/key/'journal.json').read_text())
        self.second.write_bytes(b'external')
        with self.assertRaises(ValueError):
            corrections.restore(job)
        self.assertEqual(self.first.read_bytes(),self.mapping[self.first].read_bytes())
        self.assertEqual(self.second.read_bytes(),b'external')

    def test_invalid(self):
        link=self.root/'link'
        link.symlink_to(self.mapping[self.first])
        for mapping in ({},{self.first:link},{self.first:self.first},
                        {self.mapping[self.first]:self.first},{self.first:self.mapping[self.second]}):
            with self.assertRaises((ValueError,MutagenError)):
                repair.apply(mapping,print)
        self.check_originals()


if __name__=='__main__':
    unittest.main()
