"""Offline recovery of missing positions with actual FLAC, Opus, LRC and gains."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile
import json
import threading
import shutil
import uuid

from flask import Flask
import access_policy
import accounts
import auth_ui
import playback
import catalog
import corrections
import library_ui as lib
import pipeline as m
import repair
import repair_apply

with TemporaryDirectory() as tmp, patch.dict('os.environ',SUPRABOX_PASSWORD='fiction-local-2026'):
    for name in ('STATE','INBOX','ARCHIVE','LIBRARY'):
        p=Path(tmp)/name
        p.mkdir()
        setattr(m,name,p)
    m.TARGET='direct'
    release=str(uuid.uuid4())
    other=str(uuid.uuid4())
    def make(path,d,n,edition=release):
        m.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=duration=4:frequency={300+100*d+n}',path])
        audio=m.FLAC(path)
        audio.update(title='Test',artist='Artist',albumartist='Artist',album='Album',composer=['A','B'],
                     lyrics='Fiction',musicbrainz_albumcomment='Remaster',date='2024',
                     tracknumber=str(n),discnumber=str(d),tracktotal='2',disctotal='2',
                     musicbrainz_albumid=edition,musicbrainz_trackid=str(uuid.uuid4()),
                     musicbrainz_releasetrackid=str(uuid.uuid4()))
        audio.save()
        return path
    files=[]
    for d in (1,2):
        f=make(m.ARCHIVE/f'{d}-01.flac',d,1)
        op=m.LIBRARY/f'{d}-01.opus'
        m.run(['ffmpeg','-v','error','-i',f,'-c:a','libopus',op])
        for path,root in ((f,'archive'),(op,'library')):
            files.append(catalog.read(path,root,path.name,catalog.stamp(path)))
    originals={p:m.digest(p) for base in (m.LIBRARY,m.ARCHIVE) for p in base.iterdir()}
    album=dict(id='a',artist='Artist',album='Album',year='2024',files=files,flac=2,opus=2)
    lib.albums={'a':album}
    lib.data=dict(lib.data,files={f['id']:f for f in files})
    incoming=[make(Path(tmp)/f'{d}.flac',d,2) for d in (1,2)]
    wrong=make(Path(tmp)/'wrong.flac',2,2,other)
    src=m.INBOX/'input.zip'
    job=dict(id='import',status='error',name=src.name)
    def supply(paths):
        with ZipFile(src,'w') as archive:
            for i,path in enumerate(paths):
                archive.write(path,f'test{i}.flac')
                archive.writestr(f'test{i}.lrc',f'[offset:+150]\n[00:02.30]Disque {i+1}')
        job['stamp']=m.stamp(src)
    app=Flask(__name__)
    repair.register(app,lambda:[job.copy()],lambda j,**kw:job.update(kw),threading.RLock())
    app.before_request(access_policy.guard)
    app.after_request(access_policy.restrict_response)
    app.register_blueprint(auth_ui.bp)
    playback.register(app,lambda:[job.copy()])
    password='fiction-local-2026'
    accounts.init(password)
    def login(name):
        client=app.test_client()
        csrf=client.get('/auth/session').json['csrf']
        response=client.post('/auth/login',headers={'X-SupraBox':csrf},
                             json=dict(username=name,password=password))
        assert response.status_code==200,response.data
        return client,{'X-SupraBox':response.json['csrf']}
    api,headers=login('admin')
    assert api.post('/admin/users',headers=headers,json=dict(
        action='create',username='listener',password=password)).status_code==200
    listener,member_headers=login('listener')
    assert listener.get('/repair/options').status_code==403
    assert listener.post('/repair/simulate',headers=member_headers,json={}).status_code==403
    assert api.post('/repair/apply',json={}).status_code==403
    assert api.get('/repair/options').json['albums'][0]['editions']==[release]
    def preview(rid=release,status=200):
        body=dict(job='import',album='a',mode='complete',keep=True,encode=True,position='',release=rid)
        result=api.post('/repair/simulate',headers=headers,json=body)
        assert result.status_code==status,result.json
        return result.json
    def commit(plan,status=409):
        result=api.post('/repair/apply',headers=headers,json=dict(token=plan['token'],approved=plan['required'],confirm=True))
        assert result.status_code==status,result.json
        return result.json
    job.update(status='precheck',earlyMatches=[dict(oldId='a',release=release,newRelease=release,guidance='complete')])
    choice,=api.get('/repair/options').json['jobs']
    assert choice['completeOnly'] and choice['suggested']=='a'
    job['earlyMatches']*=2
    assert not api.get('/repair/options').json['jobs']
    job['earlyMatches'].pop()
    supply(incoming[:1])
    preview('',409)
    preview(other,409)
    partial=preview()
    assert not partial['canApply'] and 'token' not in partial and len(partial['rows'])==4
    assert partial['rows'][-1]['action']=='Source FLAC manquante'
    supply([incoming[0],wrong])
    preview(status=409)
    supply(incoming*2)
    preview(status=409)
    supply(incoming)
    plan=preview()
    assert plan['required']==['1-02','2-02']
    conflict=m.LIBRARY/'2-02 - Test.opus'
    conflict.write_bytes(b'other')
    commit(plan)
    assert conflict.read_bytes()==b'other'
    conflict.unlink()
    plan=preview()
    real=repair_apply._return_file
    with patch.object(repair_apply,'_return_file') as install, patch.object(repair.logging,'exception') as error:
        def fail(source,dest):
            if dest==conflict:
                raise OSError('simulated outage')
            real(source,dest)
        install.side_effect=fail
        commit(plan)
        assert error.called
    assert originals=={p:m.digest(p) for base in (m.LIBRARY,m.ARCHIVE) for p in base.iterdir()}
    for f in files:
        f['stamp']=catalog.stamp(catalog.resolve(f['root'],f['rel']))
    plan=preview()
    initial=m.digest(src)
    with patch.object(lib,'_resume'),patch.object(lib,'notify_changes') as events:
        result=commit(plan,200)
        assert {call.args[1] for call in events.call_args_list}=={'Created','Modified'}
    assert job['status']=='done' and m.digest(src)==initial
    assert len(lib.data['pending'])==6
    assert len(lib.data['files'])==8
    assert {f['id'] for f in files}<=lib.data['files'].keys()
    lyric_urls=[]
    for f in lib.data['files'].values():
        if f['root']!='library':
            continue
        url='/listen/lyrics/'+f['id']
        assert app.test_client().get(url).status_code==401
        if f['n']==1:
            assert listener.get(url).status_code==204
            continue
        assert listener.get('/listen/stream/'+f['id'],headers={'Range':'bytes=0-3'}).status_code==206
        assert listener.get(url).json==dict(lines=[dict(ms=2150,text=f"Disque {f['disc']}")])
        lyric_urls.append(url)
    assert len(set(lyric_urls))==2
    for d in (1,2):
        for root,ext in ((m.LIBRARY,'.opus'),(m.ARCHIVE,'.flac')):
            path=root/f'{d}-02 - Test{ext}'
            assert path.with_suffix('.lrc').read_text()==f'[offset:+150]\n[00:02.30]Disque {d}'
            audio=(m.OggOpus if root==m.LIBRARY else m.FLAC)(path)
            assert audio['composer']==['A','B'] and audio['lyrics']==['Fiction']
            assert audio['musicbrainz_releasetrackid']==m.FLAC(incoming[d-1])['musicbrainz_releasetrackid']
    journal=corrections.folder()/result['backup']/'journal.json'
    body=json.loads(journal.read_text())
    actual=conflict.read_bytes()
    conflict.write_bytes(b'changed')
    try:
        corrections.restore(body)
        raise AssertionError('Changed addition removed')
    except ValueError:
        pass
    assert (m.ARCHIVE/'1-02 - Test.flac').exists()
    conflict.write_bytes(actual)
    corrections.restore(body)
    assert originals=={p:m.digest(p) for base in (m.LIBRARY,m.ARCHIVE) for p in base.iterdir()}
    # Even before the next catalogue refresh the former IDs must not expose any lyrics.
    for url in lyric_urls:
        assert listener.get(url).status_code==409
    lib.refresh()
    assert set(lib.data['files'])=={f['id'] for f in files}
    for url in lyric_urls:
        assert listener.get(url).status_code==404
    # A standalone FLAC may carry its own LRC. A stale lyric must invalidate the plan.
    for f in files:
        f['stamp']=catalog.stamp(catalog.resolve(f['root'],f['rel']))
    single=m.INBOX/'input.flac'
    shutil.copyfile(incoming[0],single)
    side=single.with_suffix('.lrc')
    side.write_text('[00:02]One')
    job.update(status='error',name=single.name,stamp=m.stamp(single))
    for base in (m.ARCHIVE,m.LIBRARY):
        additional=base/('2-02.flac' if base==m.ARCHIVE else '2-02.opus')
        if base==m.ARCHIVE:
            shutil.copyfile(incoming[1],additional)
        else:
            m.run(['ffmpeg','-v','error','-i',incoming[1],'-c:a','libopus',additional])
        files.append(catalog.read(additional,'archive' if base==m.ARCHIVE else 'library',
                                  additional.name,catalog.stamp(additional)))
    lib.albums={'a':album}
    assert api.get('/repair/options').json['jobs'][0]['suggested']=='a'
    plan=preview()
    assert plan['required']==['1-02']
    side.write_text('[00:02]Two')
    commit(plan)
    assert not (m.ARCHIVE/'1-02 - Test.flac').exists()
    print('Edition, missing positions, collisions, rollback, lyrics, credits and restore OK')
