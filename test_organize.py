"""Two synthetic folder layouts, generated tones only."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import shutil
import mutagen
import community
import library_ui as lib
import organize
import pipeline as m
import preferences
import session_fixture
import server

with TemporaryDirectory() as tmp:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        path = Path(tmp)/name
        path.mkdir()
        setattr(m,name,path)
    community.init()
    preferences.init()
    server.password=b'test'
    cli=server.app.test_client()
    auth=('admin','test')
    def post(action,**body):
        return cli.post('/organize/'+action,auth=auth,headers={'X-SupraBox':server.token},json=body)
    title='Valley of Test Tones (Remastered)'
    old=m.ARCHIVE/(title+' [E]')
    opus=m.LIBRARY/'ToneLab/ToneLab - Valley of Test Tones (1986)'
    new=m.ARCHIVE/'ToneLab'/title
    dest=m.LIBRARY/'ToneLab'/title
    for folder,ext in [(old,'flac'),(opus,'opus')]:
        folder.mkdir(parents=True)
        sample=Path(tmp)/('sample.'+ext)
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=450:duration=2',sample])
        for i in range(1,9):
            song='Signal' if i==1 else f'Song {i}'
            p=folder/(f'{i}. {song} (Remastered).flac' if ext=='flac' else f'{i:02} - {song}.opus')
            shutil.copyfile(sample,p)
            tags=mutagen.File(p)
            tags.update(dict(albumartist='ToneLab',album=title,date='2017',title=song,tracknumber=str(i)))
            tags.save()
    (old/'cover.jpg').write_bytes(b'image')
    lyric=opus/'01 - Signal.lrc'
    lyric.write_text('test')
    def hashes(folder):
        return {p.name:m.digest(p) for p in folder.iterdir()}
    before=hashes(old),hashes(opus)
    lib.refresh()
    assert len(lib.albums)==1
    body=dict(ids=list(lib.albums),scope='both')
    def preview():
        res=post('simulate',**body)
        assert res.status_code==200,res.data
        return res.json
    def apply(plan):
        return post('apply',**body,confirm=True,signature=plan['signature'])
    assert cli.get('/organize/history').status_code==401
    assert cli.post('/organize/apply',auth=auth).status_code==403
    def progress(ticket):
        return server.app.test_client().get('/simulation/progress',auth=auth,headers={'X-Simulation':ticket}).json
    original=organize.propose
    def watch(files,root,layout,spellings):
        current=progress('mine')
        assert current['done']==0 and current['total']==1 and organize.formats[root] in current['label']
        assert not progress('other')
        return original(files,root,layout,spellings)
    with patch.object(organize,'propose',watch):
        assert cli.post('/organize/simulate',auth=auth,headers={'X-SupraBox':server.token,'X-Simulation':'mine'},json=body).status_code==200
    assert not progress('mine')
    plan=preview()
    assert len(plan['rows'])==2 and all(len(r['tracks'])==8 for r in plan['rows'])
    assert all(r['dest']=='ToneLab/'+title for r in plan['rows'])
    assert {r['root']:r['kind'] for r in plan['rows']}=={'archive':'tree','library':'name'}
    assert not any(r['casing'] for r in plan['rows'])  # sidecars are not case changes
    assert old.exists() and not new.exists()
    assert post('apply',**body,signature=plan['signature']).status_code==409
    assert len(post('simulate',ids=body['ids'],scope='archive').json['rows'])==1
    preferences.save(dict(changes={'FOLDER_LAYOUT':'year'}))
    assert preview()['rows'][0]['dest'].endswith(' (2017)')
    assert apply(plan).status_code==409
    preferences.save(dict(changes={'FOLDER_LAYOUT':'album'}))
    dest.mkdir()
    assert preview()['skipped'] and apply(plan).status_code==409 and old.exists()
    dest.rmdir()
    extra=old/'foreign.mp3'
    extra.touch()
    assert preview()['skipped']
    extra.unlink()
    extra.symlink_to(lyric)
    assert preview()['skipped']
    extra.unlink()
    with patch('organize.lib.writable',return_value=False):
        assert apply(preview()).status_code==409
    for invalid in [[], ['case'], ['name','name'], 'tree', [None]]:
        assert post('apply',**body,confirm=True,signature=plan['signature'],kinds=invalid).status_code==409
    with patch('organize.jelly.notify') as notify:
        result=post('apply',**body,confirm=True,signature=plan['signature'],kinds=['tree'])
        assert result.status_code==200,result.data
        assert new.exists() and opus.exists() and not dest.exists() and not notify.called
        assert post('restore',id=result.json['id'],confirm=True).status_code==200
        assert (hashes(old),hashes(opus))==before and not notify.called
    rename=organize.rename
    def fail_second(a,b):
        if a==opus:
            raise OSError()
        rename(a,b)
    with patch('organize.rename',side_effect=fail_second):
        assert apply(preview()).status_code==409
    assert (hashes(old),hashes(opus))==before
    for f in lib.data['files'].values():
        f['added']=123
    with patch('organize.jelly.notify') as notify:
        result=apply(preview())
        assert result.status_code==200,result.data
        assert (hashes(new),hashes(dest))==before
        assert not old.exists() and not opus.exists() and not preview()['rows']
        assert [x.args[1] for x in notify.call_args_list]==['Deleted','Created']
        assert all(len(x.args[0])==8 for x in notify.call_args_list)
        def undo():
            return post('restore',id=result.json['id'],confirm=True)
        (dest/'other.txt').touch()
        assert undo().status_code==409 and new.exists()
        (dest/'other.txt').unlink()
        assert undo().status_code==200 and undo().status_code==409
        assert (hashes(old),hashes(opus))==before
        assert notify.call_count==4
        assert not new.parent.exists()
        assert len(lib.data['files'])==16 and all(f['added']==123 for f in lib.data['files'].values())
    # A process killed between volumes leaves only a durable intent and the first move.
    job=organize.simulate(body['ids'],'both')
    job.update(id='b'*32,time=1,status='applying')
    organize.save(job)
    new.parent.mkdir()
    rename(old,new)
    with patch('organize.jelly.notify'):
        assert post('restore',id=job['id'],confirm=True).status_code==200
    assert (hashes(old),hashes(opus))==before
    print('ToneLab · 8 FLAC + 8 Opus, 2 sidecars, preview, conflict, failure, apply and undo OK')

    # Two spellings in the archive and a single reference in Jellyfin.
    import threading
    import time
    import uuid
    alternate=m.ARCHIVE/'TONELAB'/title.upper()
    alternate.parent.mkdir()
    old.rename(alternate)
    keep=m.ARCHIVE/'ToneLab'/'Other'
    keep.mkdir(parents=True)
    lib.refresh()
    body.update(ids=list(lib.albums),scope='archive')
    selection=preview()
    assert len(selection['rows'])==1 and selection['rows'][0]['casing'],selection
    assert selection['rows'][0]['kind']=='case'
    assert selection['rows'][0]['dest']=='ToneLab/'+title
    conflict=keep.parent/title.lower()
    conflict.mkdir()
    assert preview()['skipped'] and apply(selection).status_code==409
    conflict.rmdir()
    assert m.album_folder([dict(albumartist=[a],album=[b]) for a,b in
                           [('ToneLab','ONE'),('TONELAB','one')]],'album').name=='ONE'
    candidates=[dict(root='archive',rel='XYZ/Album/a.flac',artist='XYZ',artistId='x'),
                dict(root='library',rel='Xyz/ALBUM/a.opus',artist='Xyz',artistId='x')]
    assert m.canonical_folder(Path('XYZ/Album'),m.folder_spellings(candidates))==Path('Xyz/ALBUM')
    candidates[1]['artistId']='y'
    try:
        m.canonical_folder(Path('XYZ/Album'),m.folder_spellings(candidates))
        raise AssertionError('Conflicting artist IDs accepted')
    except ValueError:
        pass

    def begin(ticket,action,**payload):
        return cli.post('/organize/'+action,auth=auth,headers={'X-SupraBox':server.token,
                        'X-Organization':ticket},json=payload)
    def follow(ticket):
        return cli.get('/organize/progress/'+ticket,auth=auth)
    def finish(ticket):
        for _ in range(500):
            state=follow(ticket).json
            if not state['running']:
                return state
            time.sleep(.01)
        raise AssertionError('No result')
    ticket=uuid.uuid4().hex
    assert follow(ticket).status_code==404
    assert begin(ticket,'simulate',**body).status_code==202
    result=finish(ticket)
    assert result['result']['signature']==selection['signature'] and alternate.exists()
    assert begin(ticket,'simulate',**body).status_code==409
    assert cli.get('/organize/progress/'+ticket).status_code==401
    held=threading.Event()
    entered=threading.Event()
    def pause(a,b):
        entered.set()
        assert held.wait(5)
        rename(a,b)
    ticket=uuid.uuid4().hex
    with patch('organize.rename',pause):
        assert begin(ticket,'apply',**body,signature=selection['signature'],confirm=True).status_code==202
        assert entered.wait(4)
        try:
            for _ in range(2):
                live=follow(ticket).json
                assert live['running'] and 'Déplacement' in live['label'] and live['total']==1
            assert begin(uuid.uuid4().hex,'simulate',**body).status_code==409
        finally:
            held.set()
        final=finish(ticket)
    assert final['code']==200 and final['result']['tracks']==dict(archive=8,library=0),final
    assert final['result']['harmonized']==1 and hashes(new)==before[0]
    assert not alternate.parent.exists() and keep.exists()
    assert follow(ticket).json==final and not preview()['rows']
    ticket=uuid.uuid4().hex
    assert begin(ticket,'restore',id=final['result']['id'],confirm=True).status_code==202
    assert finish(ticket)['result']['status']=='restored'
    assert hashes(alternate)==before[0] and not new.exists()
    ticket=uuid.uuid4().hex
    assert begin(ticket,'apply',**body,signature='changed',confirm=True).status_code==202
    assert finish(ticket)['code']==409 and alternate.exists() and not lib.state['busy']
    print('Case variants, collisions, live progress, reconnect, scoped undo and stale simulation OK')

    # Opus with the artist already present in the album directory.
    cal=m.LIBRARY/'StudioTest/StudioTest - Les sons d’essai (2014)'
    cal.mkdir(parents=True)
    track=cal/'01.opus'
    shutil.copyfile(Path(tmp)/'sample.opus',track)
    tags=mutagen.File(track)
    tags.update(dict(albumartist='StudioTest',album='Les sons d’essai',date='2014'))
    tags.save()
    files=[dict(root='library',rel=str(track.relative_to(m.LIBRARY)),release='',stamp=organize.catalog.stamp(track))]
    assert organize.propose(files,'library','artist_year') is None
    for layout,name in [('year','Les sons d’essai (2014)'),('artist_prefix','StudioTest - 2014 - Les sons d’essai')]:
        row=organize.propose(files,'library',layout)
        assert row['kind']=='name' and row['dest']=='StudioTest/'+name
    print('StudioTest · conservation du nom et deux variantes de renommage OK')
