"""Offline repair sources, synthetic tones only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import shutil
import zipfile

from mutagen.flac import FLAC
import pipeline as m
from repair_sources import sources


def reject(job):
    try:
        sources(job)
    except ValueError:
        return
    raise AssertionError('Source non fiable acceptée')


def tone(path, hz):
    m.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
           f'sine=frequency={hz}:duration=2', path])


with TemporaryDirectory() as tmp:
    root = Path(tmp)
    m.INBOX, m.STATE = root/'inbox', root/'state'
    m.INBOX.mkdir()
    m.STATE.mkdir()
    single = m.INBOX/'Essai.FLAC'
    tone(single, 330)
    job = dict(id='single', name=single.name, stamp=m.stamp(single), status='error')
    assert sources(job) == [dict(path=single, disc=1, n=1, title='Essai', seconds=2.0)]
    for status in ('running', 'done', 'precheck', 'queued_publish', 'ignored'):
        reject(dict(job, status=status))
    reject(dict(job, submitted=True))
    reject(dict(job, name='../Essai.FLAC'))
    reject(dict(job, name=str(single)))
    with patch('pipeline.stamp', side_effect=[job['stamp'], 'changed']):
        reject(job)
    a = FLAC(single)
    a.update(discnumber='2/3', tracknumber='07/15', title='Même titre')
    a.save()
    reject(job)
    job.update(stamp=m.stamp(single), status='review')
    assert sources(job) == [dict(path=single, disc=2, n=7, title='Même titre', seconds=2.0)]
    link = m.INBOX/'link.flac'
    link.symlink_to(single)
    reject(dict(job, name=link.name))
    broken = m.INBOX/'broken.flac'
    broken.write_bytes(single.read_bytes()[:9000])
    reject(dict(job, name=broken.name, stamp=m.stamp(broken)))

    folder = m.STATE/'work'/'album'/'flac'
    folder.mkdir(parents=True)
    archive = m.INBOX/'Album.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        for disc in (2, 1):
            p = folder/f'{3-disc}.flac'
            tone(p, disc*220)
            a = FLAC(p)
            a.update(discnumber=str(disc), tracknumber='1', disctotal='2', tracktotal='1',
                     title='Même titre')
            a.save()
            z.write(p, f'CD{disc}/01.flac')
    hashes = {p.name:m.digest(p) for p in m.flacs(folder)}
    job = dict(id='album', status='review', name=archive.name, stamp=m.stamp(archive),
               count=2, hashes=hashes, duplicates=[dict(folder='existing')])
    expected = [dict(path=folder/f'{3-d}.flac', disc=d, n=1, title='Même titre', seconds=2.0)
                for d in (1, 2)]
    assert sources(job) == expected
    assert sources(dict(job, status='error')) == expected
    reject(dict(job, count=3))
    reject(dict(job, hashes={}))
    reject(dict(job, id='../album'))
    (folder.parent.parent/'alias').symlink_to(folder.parent)
    reject(dict(job, id='alias'))
    with zipfile.ZipFile(archive, 'w') as z:
        z.write(single, 'new.flac')
    reject(job)
    reject(dict(job, status='error', stamp=m.stamp(archive)))
    p = folder/'1.flac'
    job.update(stamp=m.stamp(archive))
    backup = root/'backup.flac'
    p.rename(backup)
    reject(job)
    p.symlink_to(backup)
    reject(job)
    p.unlink()
    shutil.copyfile(backup, p)
    a = FLAC(p)
    a['title'] = 'Altéré'
    a.save()
    reject(job)
    shutil.copyfile(folder/'2.flac', p)
    reject(job)
    hashes[p.name] = m.digest(p)
    reject(job)
    print('FLAC isolé, multidisque, versions périmées, erreurs, liens et doublons OK')
