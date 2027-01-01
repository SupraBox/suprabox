"""Integration between staged FLAC previews, differential journal and rollback."""
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import catalog
import corrections
import maintenance
import pipeline as m
from mutagen.flac import FLAC


def exercise(fail=False,overflow=False):
    with tempfile.TemporaryDirectory() as tmp, patch.object(m,'ARCHIVE',Path(tmp)/'music'), patch.object(m,'STATE',Path(tmp)/'state'):
        m.ARCHIVE.mkdir()
        work=m.STATE/'preview'
        work.mkdir(parents=True)
        plan=dict(id='b'*32,album='a',name='Sample',layout='single-archive',kind='retag',items=[])
        originals={}
        for i in range(2):
            name=str(i)+'.flac'
            path=m.ARCHIVE/name
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','anullsrc=d=0.25','-metadata','title=Initial',path])
            originals[path]=path.read_bytes()
            ref=dict(root='archive',rel=name,stamp=catalog.stamp(path))
            staged=work/name
            staged.write_bytes(originals[path])
            tags=FLAC(staged)
            tags['title']='x'*30000 if overflow and i else 'Final'
            tags.save()
            plan['items'].append(dict(source=ref,target=ref,rel=name,file=name,hash=m.digest(staged),changes=maintenance.diff(path,staged)))
        journal=corrections.folder()/plan['id']/'journal.json'
        if fail:
            write=os.pwrite
            def tear(fd,data,offset):
                if not tear.done and journal.exists() and json.loads(journal.read_text()).get('writing')==1:
                    tear.done=True
                    write(fd,b'xxxx',0)
                    raise OSError('interrupted')
                return write(fd,data,offset)
            tear.done=False
            with patch('os.pwrite',tear):
                try:
                    maintenance.publish(plan)
                except OSError as exc:
                    assert str(exc)=='interrupted'
                else:
                    raise AssertionError('Expected interrupted write')
            assert tear.done and json.loads(journal.read_text())['status']=='restored'
        else:
            maintenance.publish(plan)
            if overflow:
                assert not journal.exists()
                for path,initial in originals.items():
                    assert (m.STATE/'backups'/plan['id']/path.name).read_bytes()==initial
                return
            assert all(FLAC(p)['title']==['Final'] for p in originals)
            corrections.restore(json.loads(journal.read_text()))
        assert all(path.read_bytes()==initial for path,initial in originals.items())


if __name__=='__main__':
    exercise()
    exercise(fail=True)
    exercise(overflow=True)
    print('Retag, interruption en cours d’écriture et repli complet OK')
