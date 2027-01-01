"""Offline ZIP contract. Files are synthetic, client and job storage are temporary."""
from pathlib import Path
import shutil
import stat
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

import import_tasks as task


class Extraction(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.source=self.root/'input.zip'
        self.out=self.root/'out'
        self.out.mkdir()
        self.pack('Album/song.flac')

    def pack(self,*names):
        with zipfile.ZipFile(self.source,'w',zipfile.ZIP_DEFLATED) as z:
            for name in names:
                z.writestr(name,b'test')

    def reject(self,options=None):
        original=self.source.read_bytes()
        with self.assertRaises((ValueError,zipfile.BadZipFile)):
            task.extract(self.source,self.out,{} if options is None else options)
        self.assertEqual(self.source.read_bytes(),original)
        self.assertFalse(list(self.out.iterdir()))

    def test_layout(self):
        self.pack('Album/CD1/01.flac','Album/CD2/01.flac','Album/CD2/01.lrc',
                  'Album/cover.jpg','Album/notes.cue','__MACOSX/._01.flac')
        result=task.extract(self.source,self.out,{})
        self.assertEqual(result,{'files':['CD1 - 01.flac','CD2 - 01.flac','CD2 - 01.lrc','cover.jpg','notes.cue']})
        task.verify(self.out,task.inspect(self.source)[1])

    def test_invalid(self):
        for bad in ('../escape.flac','/absolute.flac','C:/drive.flac','a\\bad.flac',
                    'Album/bin.exe','__MACOSX/hidden.flac','Album/Song.FLAC','Other/file.flac'):
            with self.subTest(bad=bad):
                self.pack('Album/song.flac',bad)
                self.reject()
        for kind in (stat.S_IFLNK,stat.S_IFIFO):
            entry=zipfile.ZipInfo('Album/track.flac')
            entry.external_attr=(kind|0o644)<<16
            self.pack(entry)
            self.reject()
        self.pack('song.flac')
        self.reject({'destination':'../other'})
        with patch.object(task,'MAX_ENTRIES',0):
            self.reject()
        with patch.object(task,'MAX_BYTES',1024):
            with zipfile.ZipFile(self.source,'w',zipfile.ZIP_DEFLATED) as z:
                z.writestr('large.flac',b'x'*1025)
            self.reject()

    def test_crc_and_collision(self):
        with zipfile.ZipFile(self.source,'w') as z:
            z.writestr('first.flac',b'first')
            z.writestr('second.flac',b'track_data')
        self.source.write_bytes(self.source.read_bytes().replace(b'track_data',b'wrong_data',1))
        self.reject()
        self.pack('first.flac')
        occupied=self.out/'first.flac'
        occupied.write_bytes(b'old')
        with self.assertRaises(ValueError):
            task.extract(self.source,self.out,{})
        self.assertEqual(occupied.read_bytes(),b'old')
        alias=self.root/'linked'
        alias.symlink_to(self.out)
        occupied.unlink()
        with self.assertRaises(ValueError):
            task.extract(self.source,alias,{})

    def test_save_failure(self):
        import pipeline as m
        original=self.source.read_bytes()
        task.extract(self.source,self.out,{})
        with patch.object(m,'INBOX',self.root):
            save=Mock(side_effect=OSError('queue unavailable'))
            with self.assertRaises(OSError):
                m.materialize_zip(self.source,self.out,m.stamp(self.source),save)
            save.assert_called_once()
        self.assertEqual(self.source.read_bytes(),original)
        self.assertEqual((self.root/'input/song.flac').read_bytes(),b'test')

    def test_worker(self):
        import pipeline as m
        original=self.source.read_bytes()
        client=Mock()
        client.enabled.return_value=True
        def submit(op,source,destination,options):
            self.assertEqual((op,options),('extract',{}))
            with tempfile.TemporaryDirectory(dir=self.root) as job:
                job=Path(job)
                shutil.copyfile(source,job/'input.zip')
                (job/'out').mkdir()
                result=task.extract(job/'input.zip',job/'out',options)
                for name in result['files']:
                    shutil.copyfile(job/'out'/name,destination/name)
                return result
        with patch.dict(sys.modules,worker_client=client):
            client.submit.side_effect=submit
            m.unpack(self.source,self.out)
            self.assertEqual((self.out/'song.flac').read_bytes(),b'test')
            for bad in ('timeout','missing','link','extra','crc','path'):
                def broken(*args):
                    if bad=='timeout':
                        raise TimeoutError
                    result=submit(*args)
                    track=args[2]/'song.flac'
                    if bad=='path':
                        result['files']=['../song.flac']
                    if bad=='crc':
                        track.write_bytes(b'fake')
                    if bad=='extra':
                        (args[2]/'extra').touch()
                    if bad in ('missing','link'):
                        track.unlink()
                    if bad=='link':
                        track.symlink_to(self.source)
                    return result
                client.submit.side_effect=broken
                with self.subTest(bad=bad), self.assertRaises((ValueError,TimeoutError)):
                    m.source_folder(self.source,self.root/bad)
                self.assertEqual(self.source.read_bytes(),original)
            client.enabled.return_value=False
            m.source_folder(self.source,self.root/'local')
            self.assertEqual(client.submit.call_count,7)


if __name__=='__main__':
    unittest.main()
