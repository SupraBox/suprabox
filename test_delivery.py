"""Offline publication, migration and restoration on one synthetic track."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import uuid
from mutagen.flac import FLAC
from mutagen.mp3 import EasyMP3
import catalog
import delivery_ui as ui
import preferences
import pipeline as m
import duplicates


def blocked(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError('Expected collision refusal')


with TemporaryDirectory() as tmp:
    for root in ('STATE','ARCHIVE','LIBRARY','INBOX'):
        folder=Path(tmp)/root
        folder.mkdir()
        setattr(m,root,folder)
    src=m.INBOX/'artist'
    src.mkdir()
    track=src/'01.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
           'aevalsrc=0.25*sin(6.283*t*(240+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=23:s=48000',
           '-ac','2',track])
    audio=FLAC(track)
    audio.update(dict(album='Demo',artist='Artist',title='One',musicbrainz_albumid=str(uuid.uuid4()),
                      musicbrainz_trackid=str(uuid.uuid4()),tracknumber='1',tracktotal='1'))
    audio.save()
    job=dict(id='test',name=src.name,stamp=m.stamp(src))
    m.TARGET='direct'
    m.CLEAN=False
    preferences.overrides.update(DELIVERY_FORMAT='mp3',MP3_KBPS=192)
    preferences.validate(preferences.overrides)
    blocked(lambda:preferences.validate(dict(MP3_KBPS=123)))
    m.prepare(job,job.update)
    assert job['delivery']=='mp3'
    assert not duplicates.detect(m.STATE/'work'/'test'/'opus',{},print)
    m.prepare(job,job.update)
    assert job['reused']==1
    m.publish(job,job.update)
    mp3=next(m.LIBRARY.rglob('*.mp3'))
    assert EasyMP3(mp3).info.bitrate==192000
    orig=m.digest(mp3)
    master=next(m.ARCHIVE.rglob('*.flac'))
    digest=m.digest(master)
    index=catalog.scan({},print)
    album=next(iter(catalog.groups(index['files'].values()).values()))
    preferences.overrides.update(DELIVERY_FORMAT='opus')
    opus=mp3.with_suffix('.opus')
    opus.touch()
    blocked(lambda:ui.preview(album))
    opus.unlink()
    plan=ui.preview(album)
    assert plan['backupBytes']==mp3.stat().st_size
    folder=ui.archive()/'sample'
    with patch.object(ui.lib,'notify_changes') as notify,patch.object(ui.lib,'_install'),patch.object(ui.lib,'_resume'):
        ui.install(folder,plan)
        assert not mp3.exists() and opus.exists()
        assert [x.args[1] for x in notify.call_args_list]==['Deleted','Created']
        saved=ui.journal(folder)
        mp3.touch()
        blocked(lambda:ui.install(folder,saved,True))
        mp3.unlink()
        data=opus.read_bytes()
        opus.write_bytes(b'changed')
        blocked(lambda:ui.install(folder,saved,True))
        opus.write_bytes(data)
        ui.install(folder,saved,True)
        assert m.digest(mp3)==orig and not opus.exists() and m.digest(master)==digest
        assert notify.call_count==4
        # A concurrent creator must win even after a valid preview.
        changed=next(iter(catalog.groups(catalog.scan({},print)['files'].values()).values()))
        plan=ui.preview(changed)
        original_rename=ui.organize.rename
        def race(src,dst):
            if dst==opus:
                opus.write_bytes(b'other writer')
            original_rename(src,dst)
        with patch.object(ui.organize,'rename',side_effect=race):
            try:
                ui.install(ui.archive()/'race',plan)
            except FileExistsError:
                pass
            else:
                raise AssertionError('Expected late collision')
        assert m.digest(mp3)==orig and opus.read_bytes()==b'other writer' and notify.call_count==4
print('MP3, Opus, collision, restauration et notifications OK')
