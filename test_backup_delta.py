"""Offline restore and retention of mixed differential and full corrections."""
import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import backups
import catalog
import corrections
import flac_fast
import pipeline as m


def sha(data):
    return hashlib.sha256(data).hexdigest()


class DeltaRestore(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base=Path(tmp.name)
        for key in ('STATE','ARCHIVE','LIBRARY'):
            (base/key).mkdir()
            change=patch.object(m,key,base/key)
            change.start()
            self.addCleanup(change.stop)
        self.job=dict(id='a'*32,status='applied',time=time.time(),items=[])
        self.directory=corrections.folder()/self.job['id']
        self.directory.mkdir(parents=True)
        self.path=m.ARCHIVE/'01.flac'
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','anullsrc=d=0.25',
               '-metadata','title=Initial',self.path])
        self.before=self.path.read_bytes()
        header=flac_fast.read_header(self.path)
        self.size=len(header)
        final=header.replace(b'Initial',b'Updated')
        self.assertNotEqual(header,final)
        self.after=final+self.before[self.size:]
        self.path.write_bytes(self.after)
        self.backup=self.directory/'0.header'
        self.backup.write_bytes(header)
        self.row=dict(root='archive',rel=self.path.name,dest=self.path.name,file='0',
                      name='Demo',albumId='one',old=sha(self.before),new=sha(self.after),
                      delta=dict(size=self.size,before=sha(header),after=sha(final),
                                 audio=sha(self.before[self.size:])))
        self.job['items'].append(self.row)
        corrections.save(self.job)

    def test_inventory_mixed_restore_and_purge(self):
        other=m.LIBRARY/'song.opus'
        other.write_bytes(b'changed')
        (self.directory/'1').write_bytes(b'original')
        orphan=self.directory/'9.header'
        orphan.write_bytes(b'unrelated')
        self.job['items'].append(dict(root='library',rel=other.name,dest=other.name,name='Other',
                                      albumId='two',old=sha(b'original'),new=m.digest(other)))
        corrections.save(self.job)
        self.assertEqual(backups.inventory()['bytes'],self.size+8)
        corrections.restore(self.job,['one'])
        self.assertEqual(self.path.read_bytes(),self.before)
        self.assertEqual(other.read_bytes(),b'changed')
        corrections.restore(self.job)
        self.assertEqual(other.read_bytes(),b'original')
        self.assertEqual(backups.inventory(('correction',self.job['id']))['bytes'],0)
        self.assertFalse(self.backup.exists())
        self.assertTrue(orphan.exists())
        with self.assertRaises(ValueError):
            corrections.restore(json.loads((self.directory/'journal.json').read_text()))

    def test_interrupted_apply_and_resume(self):
        self.job['status']='applying'
        corrections.save(self.job)
        self.assertTrue(backups.inventory()['jobs'][0]['protected'])
        with patch.object(flac_fast,'restore_header',side_effect=OSError):
            with self.assertRaises(OSError):
                corrections.restore(self.job)
        journal=json.loads((self.directory/'journal.json').read_text())
        self.assertEqual(journal['status'],'restoring')
        self.path.write_bytes(self.before)
        with patch.object(flac_fast,'restore_header') as restore:
            corrections.restore(journal)
            restore.assert_not_called()
        self.assertEqual(journal['status'],'restored')

    def test_torn_header_needs_exact_marker_and_identity(self):
        self.row['stamp']=catalog.stamp(self.path)
        damaged=b'XXXX'+self.after[4:]
        self.path.write_bytes(damaged)
        for status,writing in [('applied',0),('restoring',0),('applying',None),('applying',False),('applying',1)]:
            self.job.update(status=status,writing=writing)
            with self.assertRaises(ValueError):
                corrections.restore(self.job)
        self.job.update(status='applying',writing=0)
        with patch.dict(self.row,stamp=[len(damaged),0,-1]):
            with self.assertRaises(ValueError):
                corrections.restore(self.job)
        self.path.write_bytes(damaged[:-1]+bytes([damaged[-1]^1]))
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.path.write_bytes(damaged)
        with patch.dict(self.row,old='0'*64):
            with self.assertRaises(ValueError):
                corrections.restore(self.job)
        with patch.object(flac_fast,'restore_header',side_effect=OSError):
            with self.assertRaises(OSError):
                corrections.restore(self.job)
        self.assertEqual(self.job['status'],'applying')
        corrections.restore(self.job)
        self.assertEqual(self.path.read_bytes(),self.before)
        self.assertNotIn('writing',self.job)

    def test_integrity(self):
        for key in ('before','after','audio','size'):
            with self.subTest(key=key),patch.dict(self.row['delta'],{key:0}):
                with self.assertRaises(ValueError):
                    corrections.restore(self.job)
        for key in ('old','new','file','dest','root'):
            with self.subTest(key=key),patch.dict(self.row,{key:'library'}):
                with self.assertRaises(ValueError):
                    corrections.restore(self.job)
        for data in (self.after[:-1],self.after.replace(b'Updated',b'Invalid')):
            self.path.write_bytes(data)
            with self.assertRaises(ValueError):
                corrections.restore(self.job)
            self.assertEqual(self.path.read_bytes(),data)
        self.path.write_bytes(self.after)
        self.backup.write_bytes(self.after[:self.size])
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.backup.unlink()
        self.backup.symlink_to(self.path)
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.assertEqual(backups.inventory()['bytes'],0)
        self.assertEqual(self.path.read_bytes(),self.after)

    def test_linked_target_refused(self):
        alias=m.ARCHIVE/'other.flac'
        alias.hardlink_to(self.path)
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.path.unlink()
        self.path.symlink_to(alias)
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.assertEqual(alias.read_bytes(),self.after)

    def test_whole_batch_checked_before_restore(self):
        second=m.ARCHIVE/'02.flac'
        second.write_bytes(self.after+b'corrupt')
        self.job['items'].append(dict(self.row,file='1',rel=second.name,dest=second.name))
        (self.directory/'1.header').write_bytes(self.backup.read_bytes())
        with self.assertRaises(ValueError):
            corrections.restore(self.job)
        self.assertEqual(self.path.read_bytes(),self.after)
        self.assertEqual(self.job['status'],'applied')


if __name__=='__main__':
    unittest.main()
