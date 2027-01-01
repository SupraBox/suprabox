"""Offline FLAC fixtures, including an optional decoder round trip."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import flac_fast as fast


def digest(data):
    return hashlib.sha256(data).hexdigest()


def block(kind, data, last=False):
    return bytes([kind | (128 if last else 0)]) + len(data).to_bytes(3, 'big') + data


def header(n):
    return b'fLaC' + block(0, bytes(34)) + block(1, bytes(n), True)


class Fast(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name).resolve() / 'test.flac'
        self.old = header(64)
        self.audio = b'frames' * 200000
        self.path.write_bytes(self.old + self.audio)
        self.tagged = b'fLaC' + block(0, bytes(34)) + block(2, b'DEMO', True)
        self.new = fast.fit_header(self.old, self.tagged)
        self.args = dict(expected_header_hash=digest(self.old), audio_hash=digest(self.audio))

    def test_padding(self):
        for gap in (-1, 0, 1, 2, 3, 4, 5):
            fitted = fast.fit_header(header(4 + gap), self.tagged)
            if gap == 0:
                self.assertEqual(fitted, self.tagged)
            elif gap >= 4:
                self.assertEqual(fitted, self.tagged[:-8] + block(2,b'DEMO') + block(1,bytes(gap-4),True))
            else:
                self.assertIsNone(fitted)
        tagged = (self.tagged[:-8] + block(1,bytes(3)) + block(2,b'DEMO') +
                  block(1,b'') + block(6,b'picture',True))
        self.assertEqual(fast.fit_header(self.old, tagged),
                         self.tagged[:-8]+block(2,b'DEMO')+block(6,b'picture')+block(1,bytes(45),True))

    def test_split_padding(self):
        # Exercise the 24-bit limit on a smaller scale, including 1-3 spare bytes.
        with patch.object(fast, '_MAX_BLOCK', 12):
            for gap in range(1,4):
                old = header(20 + gap)
                fitted = fast.fit_header(old, self.tagged)
                self.assertEqual(len(fitted), len(old))
                self.assertEqual(fitted[50:],block(1,bytes(8+gap))+block(1,b'',True))

    def test_invalid(self):
        for bad in (b'', b'junk', self.old[:-1], header(1)+b'extra', b'fLaC'+block(0,b'',True),
                    self.old[:42]+block(0,bytes(34),True), self.old[:42]+block(127,b'',True),
                    self.old[:8]+b'X'+self.old[9:]):
            with self.assertRaises(ValueError):
                fast.fit_header(self.old, bad)
        self.path.write_bytes(self.old)
        with self.assertRaises(ValueError):
            fast.read_header(self.path)

    def test_roundtrip(self):
        self.assertEqual(fast.read_header(self.path), self.old)
        inode = self.path.stat().st_ino
        with patch('os.fsync', wraps=os.fsync) as sync:
            fast.write_header(self.path,self.new,**self.args)
            self.assertEqual(self.path.read_bytes(), self.new + self.audio)
            fast.restore_header(self.path,self.old,audio_hash=digest(self.audio))
            self.assertEqual(sync.call_count, 2)
        self.assertEqual(self.path.stat().st_ino,inode)
        self.assertEqual(self.path.read_bytes(),self.old+self.audio)

    def test_interruption(self):
        write = os.pwrite
        def partial(fd, data, offset):
            if offset:
                raise OSError('simulated interruption')
            return write(fd, data[:46], offset)
        with patch('os.pwrite',side_effect=partial), self.assertRaises(OSError):
            fast.write_header(self.path,self.new,**self.args)
        self.assertEqual(self.path.read_bytes()[len(self.old):],self.audio)
        with self.assertRaises(ValueError):
            fast.read_header(self.path)
        fast.restore_header(self.path,self.old,audio_hash=digest(self.audio))
        self.assertEqual(self.path.read_bytes(),self.old+self.audio)

    def test_refusals(self):
        for args in (dict(expected_header_hash=None),dict(expected_header_hash='0'*64),dict(audio_hash='0'*64)):
            with self.assertRaises(ValueError):
                fast.write_header(self.path,self.new,**{**self.args,**args})
        with self.assertRaises(ValueError):
            fast.write_header(self.path,self.tagged,**self.args)
        self.assertEqual(self.path.read_bytes(),self.old+self.audio)
        changed = self.old+self.audio[:-1]+b'!'
        self.path.write_bytes(changed)
        with self.assertRaises(ValueError):
            fast.restore_header(self.path,self.old,audio_hash=digest(self.audio))
        self.assertEqual(self.path.read_bytes(),changed)

    def test_replaced_during_read(self):
        original = fast._audio
        def swap(src, offset):
            result = original(src, offset)
            self.path.rename(self.path.with_suffix('.previous'))
            self.path.write_bytes(self.old+self.audio)
            return result
        with patch.object(fast,'_audio',side_effect=swap), self.assertRaises(ValueError):
            fast.write_header(self.path,self.new,**self.args)
        for path in self.path.parent.iterdir():
            self.assertEqual(path.read_bytes(),self.old+self.audio)

    def test_mutation_during_write(self):
        write = os.pwrite
        def corrupt(fd, data, offset):
            count = write(fd, data, offset)
            write(fd, b'!', len(self.old)+1)
            return count
        with patch('os.pwrite',side_effect=corrupt), self.assertRaises(ValueError):
            fast.write_header(self.path,self.new,**self.args)

    def test_links(self):
        link = self.path.with_suffix('.link')
        link.symlink_to(self.path)
        with self.assertRaises(ValueError):
            fast.read_header(link)
        link.unlink()
        os.link(self.path, link)
        with self.assertRaises(ValueError):
            fast.write_header(self.path,self.new,**self.args)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg unavailable')
    def test_real_flac(self):
        other = self.path.with_suffix('.tag.flac')
        def ff(*args):
            return subprocess.check_output(['ffmpeg','-v','error','-y',*args])
        ff('-f','lavfi','-i','sine=duration=1',self.path)
        ff('-i',self.path,'-c','copy','-metadata','title=Demo',other)
        data = self.path.read_bytes()
        old = fast.read_header(self.path)
        new = fast.fit_header(old, fast.read_header(other))
        self.assertIn(b'Demo',new)
        before = ff('-i',self.path,'-f','s16le','-')
        fast.write_header(self.path,new,expected_header_hash=digest(old),audio_hash=digest(data[len(old):]))
        self.assertEqual(self.path.read_bytes(),new+data[len(old):])
        self.assertEqual(ff('-i',self.path,'-f','s16le','-'),before)


if __name__ == '__main__':
    unittest.main()
