"""Read-only folder checks against disposable music and sidecars."""
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from unittest.mock import patch
import mutagen
import catalog
import health_ui
import library_ui
import pipeline as m
import preferences


with TemporaryDirectory() as tmp, patch.object(library_ui,'writable',return_value=True):
    base=Path(tmp)
    for name in ('STATE','ARCHIVE','LIBRARY'):
        folder=base/name
        folder.mkdir()
        setattr(m,name,folder)
    albums={}
    for ext in ('flac','opus'):
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=duration=1',base/('tone.'+ext)])

    def add(key,root,rel,album,disc=1,discs=1,title='Même titre'):
        path=catalog.ROOTS()[root]/rel
        path.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(base/('tone'+path.suffix),path)
        audio=mutagen.File(path)
        audio.update(dict(albumartist='Groupe',album=album,date='2017',title=title,
                          tracknumber='1',tracktotal='1',discnumber=str(disc),disctotal=str(discs)))
        audio.save()
        row=catalog.read(path,root,rel,catalog.stamp(path))
        albums.setdefault(key,dict(id=key,album=album,artist='Groupe',files=[]))['files'].append(row)
        return path

    def audit(layout='album'):
        with patch.dict(preferences.overrides,FOLDER_LAYOUT=layout):
            return health_ui.organization(albums,lambda _:None)

    song=add('one','archive','Ancien/01 - Même titre.flac','Simple')
    add('one','library','Groupe/Simple/01 - Même titre.opus','Simple')
    for d in (1,2):
        add('two','archive',f'Groupe/Double/CD{d}/01 - Même titre.flac','Double',d,2)
        add('two','library',f'Groupe/Double/{d}-01 - Même titre.opus','Double',d,2)
    (m.ARCHIVE/'Groupe/Double/cover.jpg').touch()
    (m.ARCHIVE/'Groupe/Double/Artwork').mkdir()
    (m.ARCHIVE/'Groupe/Double/Artwork/booklet.pdf').touch()
    (m.ARCHIVE/'Groupe/Double/01 - Même titre.lrc').touch()
    song.with_suffix('.LRC').touch()
    song.with_name('absent.lrc').touch()
    (m.ARCHIVE/'Groupe/Vide').mkdir()
    (m.ARCHIVE/'Groupe/Seul').mkdir()
    (m.ARCHIVE/'Groupe/Seul/cover.png').touch()
    (m.ARCHIVE/'.cache').mkdir()
    (m.ARCHIVE/'.cache/absent.lrc').touch()
    (m.ARCHIVE/'Groupe/Double/CD1/cover.jpg').touch()
    (m.ARCHIVE/'Lien').symlink_to(m.ARCHIVE/'Groupe',target_is_directory=True)
    (m.LIBRARY/'non-indexé').mkdir()
    (m.LIBRARY/'non-indexé/song.mp3').touch()
    (m.LIBRARY/'non-indexé/song.lrc').touch()
    (m.LIBRARY/'non-indexé/cover.jpg').touch()
    before={str(p):p.lstat().st_mtime_ns for p in base.rglob('*')}
    r=audit()
    assert [x['id'] for x in r['moves']]==['one'] and not r['blocked'],r
    assert not r['names'] and {x['id'] for x in r['trees']}=={'one','two'}
    assert r['empty']==['archive/Groupe/Vide']
    assert set(r['orphan'])=={'archive/Ancien/absent.lrc','archive/Groupe/Seul/cover.png'},r
    assert before=={str(p):p.lstat().st_mtime_ns for p in base.rglob('*')}
    for layout,dest in [('year','Groupe/Simple (2017)'),('prefix','Groupe/2017 - Simple')]:
        assert {x['dest'] for x in audit(layout)['moves'] if x['id']=='one'}=={dest}
    with patch.object(library_ui,'writable',return_value=False):
        assert not audit()['moves']
    link=song.with_name('annexe.jpg')
    link.symlink_to(song)
    assert not audit()['moves'] and 'Lien' in audit()['blocked'][0]['reason']
    link.unlink()
    add('collision','archive','Autre/Erreur.flac','Simple')
    r=audit()
    assert not r['moves'] and len(r['blocked'])==2
    assert len(r['names'])==1 and r['names'][0]['expected']=='01 - Même titre.flac'
    (m.ARCHIVE/'Groupe/Simple').mkdir()
    assert all('occupée' in x['reason'] for x in audit()['blocked'])
    add('raw','archive','Groupe/Brut/Même titre.flac','Brut')
    assert any(x['id']=='raw' for x in audit()['names'])
    print('Classement, éditions, titres identiques, liens, collisions et annexes OK')
