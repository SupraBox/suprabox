"""Offline batch with actual codecs and temporary reference databases."""
from pathlib import Path
import json
import sqlite3
import tempfile
from unittest.mock import patch
import uuid
from mutagen.flac import FLAC
import library_migration as engine
import library_ui as lib
import pipeline as m
import preferences
import delivery


def blocked(call):
    try:
        call()
    except ValueError:
        return
    raise AssertionError('Expected refusal')


def make(i):
    master=m.ARCHIVE/f'{i}.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
           f'aevalsrc=0.25*sin(6.283*t*({240+i*100}+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=23:s=48000',
           '-ac','2',master])
    audio=FLAC(master)
    audio.update(dict(album=f'Demo {i}',artist='Artist',title='One',musicbrainz_albumid=str(uuid.uuid4()),
                      musicbrainz_trackid=str(uuid.uuid4()),tracknumber='1',tracktotal='1'))
    audio.save()
    delivery.encode(master,m.LIBRARY/f'{i}.mp3',dict(format='mp3',encoder='libmp3lame',kbps=192))


with tempfile.TemporaryDirectory() as tmp, patch.object(engine.jelly,'notify') as notify, patch.object(lib,'_resume'):
    for root in ('STATE','ARCHIVE','LIBRARY','INBOX'):
        folder=Path(tmp)/root
        folder.mkdir()
        setattr(m,root,folder)
    m.TARGET='direct'
    preferences.overrides.update(DELIVERY_FORMAT='opus')
    make(1)
    make(2)
    lib.refresh()
    orig={p:m.digest(p) for base in (m.LIBRARY,m.ARCHIVE) for p in base.iterdir()}
    (m.LIBRARY/'1.OPUS').touch()
    plan=engine.simulate()
    assert len(plan['blocked'])==1 and len(plan['plans'])==1,plan
    (m.LIBRARY/'1.OPUS').unlink()
    plan=engine.simulate()
    assert len(plan['plans'])==2 and not plan['errors'],plan
    token=plan['token']
    blocked(lambda:engine.apply(token+'1'))
    row=plan['plans'][0]['rows'][0]
    db=m.STATE/'playlists'/'private.sqlite'
    db.parent.mkdir()
    with sqlite3.connect(db) as con:
        con.execute('CREATE TABLE drafts(body)')
        con.execute('CREATE TABLE notes(id)')
        con.execute('INSERT INTO drafts VALUES (?)',(json.dumps([{'pinned':[row['oldId']]}]),))
    blocked(lambda:engine.apply(token))
    assert engine.status(token)['phase']=='review'
    with con:
        con.execute('DELETE FROM drafts')
    rename=engine.organize.rename
    class PowerLoss(BaseException):
        pass
    def interrupt(a,b):
        if a.name=='ready':
            raise PowerLoss('simulated restart')
        rename(a,b)
    with patch.object(engine.organize,'rename',interrupt):
        try:
            engine.apply(token)
            raise AssertionError()
        except PowerLoss as exc:
            assert 'simulated' in str(exc)
    assert engine.status(token)['done']==0
    assert token in {h['token'] for h in engine.history() if h['phase']=='applying'}
    assert engine.resume(token,lambda:engine.status(token)['done']==1)['done']==1
    assert engine.resume(token)['phase']=='applied'
    assert len(list(m.LIBRARY.glob('*.opus')))==2
    assert row['newId'] in lib.data['files'] and row['oldId'] not in lib.data['files']
    blocked(lambda:engine.apply(token))
    with con:
        con.execute('INSERT INTO notes VALUES (?)',(row['newId'],))
    blocked(lambda:engine.restore(token))
    with con:
        con.execute('DELETE FROM notes')
    current=m.LIBRARY/row['new']
    content=current.read_bytes()
    current.write_bytes(b'changed')
    blocked(lambda:engine.restore(token))
    current.write_bytes(content)
    assert engine.restore(token)['phase']=='restored'
    assert all(m.digest(p)==sha for p,sha in orig.items())
    assert [call.args[1] for call in notify.call_args_list]==['Deleted','Created']*3
    assert row['oldId'] in lib.data['files'] and row['newId'] not in lib.data['files']
    print('Migration réelle de deux albums fictifs, reprise, pause, références, notifications et restauration OK')
    # Reverse conversion has its own confirmation and starts from FLAC too.
    lib.refresh()
    token=engine.simulate()['token']
    prefs=preferences.overrides
    prefs['DELIVERY_FORMAT']='mp3'
    blocked(lambda:engine.apply(token))
    prefs['DELIVERY_FORMAT']='opus'
    small=engine.dp.Volume((1,),100,80,20,True)
    with patch.object(engine.single,'volume',return_value=small):
        blocked(lambda:engine.apply(token))
    assert engine.status(token)['phase']=='review'
    def race(a,b):
        if a.name=='ready':
            b.write_bytes(b'concurrent')
        rename(a,b)
    with patch.object(engine.organize,'rename',race):
        try:
            engine.apply(token)
            raise AssertionError()
        except FileExistsError:
            pass
    assert all(m.digest(p)==sha for p,sha in orig.items())
    conflict,=m.LIBRARY.glob('*.opus')
    assert conflict.read_bytes()==b'concurrent'
    conflict.unlink()
    engine.resume(token)
    lib.refresh()
    prefs['DELIVERY_FORMAT']='mp3'
    reverse=engine.simulate()
    assert len(reverse['plans'])==2,reverse
    ref=m.STATE/'queue-resume'/'private.sqlite'
    ref.parent.mkdir()
    with sqlite3.connect(ref) as queue:
        queue.execute('CREATE TABLE checkpoints(body)')
        queue.execute('INSERT INTO checkpoints VALUES (?)',(json.dumps(dict(queue=[dict(fileId=row['newId'])])),))
    blocked(lambda:engine.apply(reverse['token']))
    with queue:
        queue.execute('DELETE FROM checkpoints')
    with patch.object(delivery,'encode',wraps=delivery.encode) as encode:
        engine.apply(reverse['token'])
        assert len(encode.call_args_list)==2 and all(call.args[0].suffix=='.flac' for call in encode.call_args_list)
    folder=engine._folder(reverse['token'].split('.')[0])
    backup=folder/'1'/'0'
    saved=backup.read_bytes()
    backup.write_bytes(b'changed')
    blocked(lambda:engine.restore(reverse['token']))
    backup.write_bytes(saved)
    assert engine.restore(reverse['token'])['phase']=='restored'
    assert engine.restore(token)['phase']=='restored'
    assert all(m.digest(p)==sha for p,sha in orig.items())
    print('Opus vers MP3, protection file, sauvegardes, profil et capacité OK')
