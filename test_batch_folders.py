"""Offline mixed maintenance. Use real files and interrupt a rename between volumes."""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch
import mutagen
import batch_folders as folders
import catalog
import library_ui as lib
import organize
import pipeline as m
import preferences


def reject(fn):
    try:
        fn()
    except ValueError:
        return
    raise AssertionError('Refus attendu')


with TemporaryDirectory() as tmp:
    root = Path(tmp)
    for k in ('ARCHIVE','LIBRARY','STATE'):
        path = root/k
        path.mkdir()
        setattr(m,k,path)
    preferences.overrides['FOLDER_LAYOUT']='album'
    opts=dict(scope='both',kinds=['case','name','tree'])
    lib.data['files']={}
    def track(base,rel,artist,title):
        path=base/rel
        path.parent.mkdir(parents=True,exist_ok=True)
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=415:duration=1',path])
        audio=mutagen.File(path)
        audio.update(albumartist=artist,album=title,title='Essai',tracknumber='1')
        audio.save()
        return path

    def album(*paths):
        files=[]
        for path in paths:
            key='library' if path.is_relative_to(m.LIBRARY) else 'archive'
            files.append(catalog.read(path,key,str(path.relative_to(catalog.ROOTS()[key])),catalog.stamp(path)))
        return dict(album='Essai',files=files)

    flac=track(m.ARCHIVE,'Ancien/1.flac','Groupe','Studio')
    opus=track(m.LIBRARY,'Groupe/Studio/1.opus','Groupe','Studio')
    lyric=opus.with_suffix('.lrc')
    lyric.write_text('Texte')
    before=m.digest(opus)
    group=album(flac,opus)
    staged=root/'future.opus'
    shutil.copyfile(opus,staged)
    audio=mutagen.File(staged)
    audio['album']='Concert'
    audio.save()
    fid=group['files'][1]['id']
    expected={fid:m.digest(staged)}
    def preview():
        return json.loads(json.dumps(folders.plan(group,opts,{fid:staged})))
    plan=preview()
    assert [r['dest'] for r in plan['moves']]==['Groupe/Studio','Groupe/Concert']
    assert plan['moves'][1]['extras']==['1.lrc']
    assert folders.plan(album(flac),opts,{})['moves'][0]['kind']=='tree'
    assert not folders.plan(group,dict(opts,kinds=['case']),{fid:staged})['moves']
    assert len(folders.plan(group,dict(opts,scope='archive'),{})['moves'])==1
    other=track(m.ARCHIVE,'Autre/1.flac','Groupe','Studio')
    reject(lambda:folders.validate_many([plan,folders.plan(album(other),opts,{})]))
    dest=m.LIBRARY/'Groupe/Concert'
    dest.mkdir()
    reject(lambda:folders.validate(plan))
    assert preview()['blockedMoves']
    dest.rmdir()
    with patch('library_ui.writable',return_value=False):
        reject(lambda:folders.validate(plan))
    folders.validate(plan)
    (root/'folders.json').write_text(json.dumps(plan))
    reject(lambda:folders.apply(plan,root,expected))
    assert not (root/'folder-moves.json').exists()
    backup=root/'old.opus'
    shutil.copyfile(opus,backup)
    staged.replace(opus)
    rename=organize.rename

    def interrupt(a,b):
        rename(a,b)
        raise KeyboardInterrupt

    with patch('organize.rename',interrupt):
        try:
            folders.apply(plan,root,expected)
        except KeyboardInterrupt:
            pass
    assert not flac.exists() and opus.exists()
    assert (root/'folder-moves.json').exists()
    assert json.loads((root/'folders.json').read_text())==plan
    pairs=[(opus,dest/opus.name)]
    assert folders.apply(plan,root,expected)==pairs
    assert (dest/lyric.name).read_text()=='Texte'
    assert folders.apply(plan,root,expected)==pairs
    opus.parent.mkdir()
    reject(lambda:folders.restore(plan,root))
    opus.parent.rmdir()
    with patch('organize.rename',interrupt):
        try:
            folders.restore(plan,root)
        except KeyboardInterrupt:
            pass
    assert folders.restore(plan,root)==[(dest/opus.name,opus)]
    assert flac.exists() and m.digest(opus)==expected[fid] and lyric.exists()
    assert folders.restore(plan,root)==[(dest/opus.name,opus)]
    backup.replace(opus)
    assert m.digest(opus)==before
    single=track(m.LIBRARY,'studiotest/album/01.opus','StudioTest','Album')
    case=folders.plan(album(single),dict(opts,kinds=['case']),{})
    assert case['moves'][0]['kind']=='case'
    work=root/'case'
    work.mkdir()
    folders.apply(case,work,{})
    target=m.LIBRARY/'StudioTest/Album/01.opus'
    assert target.exists()
    (target.parent/'new.txt').touch()
    reject(lambda:folders.restore(case,work))
    assert target.exists()
    print('Tags futurs, sélection, collisions, permissions, interruption et restauration OK')
