"""Offline cross-edition regression and reversible replacement through the queue."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import uuid
import zipfile
import acoustic
import duplicates as d
import session_fixture
import server as s
import pipeline as m
import library_ui as lib
import health_ui
import trash
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

# Anonymous eight-track fixture matching the observed cross-release differences.
def version(name,rate,delta):
    rows=[dict(id=name+str(i),root='library',rel=f'{name}/{i}.opus',codec='Opus',
               artist='Studio',album='Example',disc=1,n=i,kbps=rate,channels=2,rate=48000,
               recording='',release=name,groupId='group',title=f'Track {i}',
               fp="mock",seconds=100+10*i+shift*delta,stamp=[1000,i]) for i,shift in
          enumerate([.006,.002,.001,.017,.015,.011,.003,.003],1)]
    return dict(files=rows,id=name)
demo={'a':version('a',137,1),'b':version('b',272,0)}
incoming=demo['a']['files']
master=[dict(f,root='archive',codec='FLAC') for f in incoming]
def advice(files,confirmed=8):
    return d.guidance(dict(release='a',confirmed=confirmed,total=8),dict(files=files),incoming)
assert advice(master+incoming)=='keep'
assert advice(master[:-1]+incoming)=='complete'
assert advice(master+incoming,7)=='repair'
assert advice(master+incoming+master[:1])=='choose'
assert advice(master+demo['b']['files'])=='choose'
assert advice(demo['b']['files'])=='compare'
with patch.object(acoustic,'check',return_value=('ok',99.1)):
    hit,=d.collection(demo,lambda x:None)
    assert hit['confirmed']==hit['matched']==8 and hit['better'] and hit['bytes']==8000
    assert hit['removable'] and d.removal(demo,hit,'B')[0]['id']=='b'
    assert not d.complete_edition(dict(files=[dict(demo['a']['files'][0],discs=2)]))
    assert not d.complete_edition(dict(files=demo['a']['files'][1:]))
    assert not d.repeated_tracks(demo,[hit],lambda _:None)
    assert len(d.repeated_tracks(demo,[],lambda _:None))>=8
    hit['replaceable']=True
    assert d.decision([hit],'better',True)=='review'
    hit=dict(hit,newRelease=hit['release'])
    assert d.decision([hit],'better',True)=='replace'
    assert d.decision([hit],'better',False)=='review'
    assert d.decision([hit,hit],'better',True)=='review'
    assert d.decision([hit],'ask',True)=='review'
    assert d.decision([hit],'keep',True)=='keep'
    assert d.decision([dict(hit,better=False)],'better',True)=='review'
hit,=d.collection(demo,lambda x:None)
assert hit['matched']==8 and hit['confirmed']==0 and not hit['bytes'] and not hit['better']

with TemporaryDirectory() as tmp:
    root=Path(tmp)
    for name in ('STATE','INBOX','LIBRARY','ARCHIVE','EXPORT'):
        base=root/name
        base.mkdir()
        setattr(m,name,base)
    s.password=uuid.uuid4().hex.encode()
    s.init()
    m.AUTO=True
    m.CLEAN=m.DELETE_ZIP=False
    src=root/'song.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
           'aevalsrc=0.25*sin(6.283*t*(240+90*sin(2*t)))+0.2*sin(2200*t+300*sin(t*4)):d=23:s=48000','-ac','2',src])
    ref=FLAC(src)
    ref.update(dict(artist='Artist',title='One',album='Demo',tracknumber='1',tracktotal='1',
                    musicbrainz_albumid=str(uuid.uuid4()),musicbrainz_releasegroupid=str(uuid.uuid4()),
                    musicbrainz_trackid=str(uuid.uuid4())))
    ref.save()
    old=m.LIBRARY/'Artist'/'Demo'/'1.opus'
    old.parent.mkdir(parents=True)
    m.run(['ffmpeg','-loglevel','error','-i',src,'-c:a','libopus','-b:a','96k',old])
    o=OggOpus(old)
    o['musicbrainz_albumid']=str(uuid.uuid4())
    o.save()
    with zipfile.ZipFile(m.INBOX/'input.zip','w') as z:
        z.write(src,src.name)
    with patch.object(m,'run',wraps=m.run) as record:
        assert s.step()
        assert not any('libopus' in call.args[0] for call in record.call_args_list)
    paused,=s.jobs()
    assert paused['status']=='precheck' and not paused['earlyMatches'][0]['replaceable'],paused
    cli=s.app.test_client()
    def decide(action,version):
        return cli.post('/import/decision/'+action+'/'+paused['id'],auth=('admin',s.password.decode()),
                        headers={'X-SupraBox':s.token},data={'version':version}).status_code
    assert decide('encode','stale')==409
    assert cli.post('/action/publish/'+paused['id'],auth=('admin',s.password.decode()),
                    headers={'X-SupraBox':s.token}).status_code==409
    # Similar tags without a shared edition or usable audio are not proof.
    import import_review
    tagged=root/'tagged'
    tagged.mkdir()
    (tagged/'song.flac').write_bytes(src.read_bytes())
    with patch.object(acoustic,'check',return_value=('missing',None)):
        assert not import_review.pause(paused,lambda **kw:None,tagged,paused['earlyPath'],None)
        tag=FLAC(tagged/'song.flac')
        tag['musicbrainz_albumid']=o['musicbrainz_albumid']
        tag.save()
        evidence={}
        assert import_review.pause(paused,evidence.update,tagged,paused['earlyPath'],None)
        match,=evidence['earlyMatches']
        assert not match['replaceable'] and not match['confirmed']
    assert decide('encode','stale')==409
    assert decide('skip',paused['earlyVersion'])==204
    assert old.exists() and (m.INBOX/'input.zip').exists()
    assert cli.post('/action/retry/'+paused['id'],auth=('admin',s.password.decode()),
                    headers={'X-SupraBox':s.token}).status_code==204
    assert s.step()
    paused,=s.jobs()
    assert paused['status']=='precheck'
    assert decide('encode',paused['earlyVersion'])==204
    assert s.step()
    job=s.jobs()[0]
    assert job['status']=='review' and not job['duplicates'][0]['replaceable'],job
    assert job['plannedPath']==f"Artist/Demo [{job['release'][:8]}]"
    cli=s.app.test_client()
    def action(name,version=''):
        return cli.post('/action/'+name+'/'+job['id'],auth=('admin',s.password.decode()),
                        headers={'X-SupraBox':s.token},data={'version':version}).status_code
    public=cli.get('/api',auth=('admin',s.password.decode())).json['jobs'][0]
    assert public['duplicateVersion']==d.token(job['duplicates'])
    assert public['duplicates'][0]['existingFlac']==lib.albums[job['duplicates'][0]['oldId']]['flac']
    assert 'existingFlac' not in job['duplicates'][0]
    assert action('publish')==action('replace','outdated')==409
    assert action('replace',d.token(job['duplicates']))==409
    def approve_edition():
        version=d.token(s.jobs()[0]['duplicates'])
        def post(url,**data):
            return cli.post(url+job['id'],auth=('admin',s.password.decode()),
                            headers={'X-SupraBox':s.token},data=dict(version=version,**data))
        plan=post('/edition-preview/')
        assert plan.status_code==200,plan.data
        assert post('/action/edition/',ticket=plan.json['ticket'],confirm='edition').status_code==204
    approve_edition()
    old.touch()
    lib.refresh()
    assert s.step() and s.jobs()[0]['status']=='review' and old.exists()
    approve_edition()
    with patch('jelly.notify') as notify,patch('library_ui._resume'):
        assert s.step()
        assert s.jobs()[0]['status']=='done',s.jobs()[0]
        assert (m.LIBRARY/job['plannedPath']).is_dir() and (m.ARCHIVE/job['plannedPath']).is_dir()
        assert [x.args[1] for x in notify.call_args_list]==['Deleted','Created']
    assert not old.exists() and len(trash.summary())==1 and len(lib.data['files'])==2
    assert len(list(m.ARCHIVE.rglob('*.flac')))==len(list(m.LIBRARY.rglob('*.opus')))==1
    trash.restore(trash.summary()[0]['id'],print)
    assert old.is_file()
    lib.refresh()
    health_ui.run(True)
    assert health_ui.state['message']=='Analyse terminée'
    import json
    report=json.loads((m.STATE/'health.json').read_text())
    assert len(report['pairs'])==1 and report['savings']==old.stat().st_size,report
    import time
    hit,=report['pairs']
    assert hit['removable']
    def remove(**overrides):
        body=dict(confirm=True,report=report['time'],a=hit['version'],b=hit['newVersion'],side='A',days=trash.days)
        return cli.post('/maintenance/health/duplicate',auth=('admin',s.password.decode()),
                        headers={'X-SupraBox':s.token},json={**body,**overrides}).status_code
    assert remove(confirm=False)==400 and remove(side='C')==409
    assert remove(report=0)==409 and remove(b='stale')==409 and old.exists()
    with patch('jelly.notify') as notify:
        assert remove()==202
        for _ in range(500):
            if not lib.state['busy']: break
            time.sleep(.01)
        assert not lib.state['busy'] and not lib.state['error'],lib.state
        assert notify.call_args.args==([old],'Deleted')
    assert not old.exists() and remove()==409
    assert len(list(m.LIBRARY.rglob('*.opus')))==len(list(m.ARCHIVE.rglob('*.flac')))==1
    trash.restore(trash.summary()[0]['id'],print)
    assert old.is_file()

    # Two independent physical copies. The first pair shares a single logical ID.
    import shutil
    master=next(m.ARCHIVE.rglob('*.flac'))
    extra=m.ARCHIVE/'Another copy'/master.name
    extra.parent.mkdir()
    shutil.copyfile(master,extra)
    lib.refresh()
    health_ui.run(False)
    def audit():
        return cli.get('/maintenance/health',auth=('admin',s.password.decode())).json['report']
    report=audit()
    assert len(report['pairs'])==2,report['pairs']
    hit=next(p for p in report['pairs'] if p['root']=='archive')
    assert hit['oldId']==hit['newId']
    assert any('numéro de piste répété' in i for r in report['findings'] for i in r['issues'])
    def wait_done():
        for _ in range(500):
            if not lib.state['busy']: break
            time.sleep(.01)
        assert not lib.state['busy'] and not lib.state['error'],lib.state
    assert remove(side='A' if hit['folder']=='Another copy' else 'B')==202
    wait_done()
    assert not extra.exists() and master.exists() and remove()==409
    updated=audit()
    assert updated['projected'] and len(updated['pairs'])==1 and updated['pairs'][0]['current']
    assert not any('FLAC' in i and 'répété' in i for r in updated['findings'] for i in r['issues'])
    assert not any('Another copy/' in f['path'] for r in updated['findings'] for f in r['tracks'])
    assert updated['savings']==old.stat().st_size
    hit=updated['pairs'][0]
    with patch('jelly.notify'):
        assert remove()==202
        wait_done()
    assert not audit()['pairs'] and not audit()['savings'] and master.exists() and not old.exists()
    print('Two consecutive trash operations, same-ID duplicate, updated diagnostics and savings OK')

    # A distinct release with two tracks replacing a one-track library copy.
    existing=next(m.LIBRARY.rglob('*.opus'))
    original=m.digest(existing)
    source=m.INBOX/'Other'
    source.mkdir()
    ident=uuid.uuid4().hex
    release=str(uuid.uuid4())
    work=m.STATE/'work'/ident
    hashes={}
    for ext,sample,reader in [('flac',master,FLAC),('opus',existing,OggOpus)]:
        (work/ext).mkdir(parents=True)
        for n in (1,2):
            path=work/ext/f'{n}.{ext}'
            shutil.copyfile(sample,path)
            tags=reader(path)
            tags.update(dict(tracknumber=str(n),tracktotal='2',title=f'New {n}',musicbrainz_albumid=release))
            tags.save()
            hashes[path.name]=m.digest(path)
            if ext=='flac':
                shutil.copyfile(path,source/path.name)
    lib.refresh()
    hits=d.detect(work/'opus',lib.albums,lambda **kw:None)
    assert len(hits)==1 and hits[0]['sameGroup'] and not hits[0]['replaceable'],hits
    job=dict(id=ident,artist='Artist',album='Other',count=2,name=source.name,release=release,
             stamp=m.stamp(source),hashes=hashes,status='review',duplicates=hits)
    stale=dict(job,id=uuid.uuid4().hex)
    s.save(stale)
    s.save(job)
    s.scan()
    assert s.jobs()[0]['status']=='review' and s.jobs()[1]['status']=='obsolete'
    assert existing.exists() and source.is_dir()
    # Same release with a missing disc. Require every old recording anew.
    oldRelease=hits[0]['release']
    for path in (work/'opus').glob('*.opus'):
        tags=OggOpus(path)
        tags['musicbrainz_albumid']=oldRelease
        if path.name=='2.opus':
            tags['musicbrainz_trackid']=str(uuid.uuid4())
        tags.save()
    partial=d.detect(work/'opus',lib.albums,lambda **kw:None)
    assert partial[0]['confirmed']==1,partial
    candidate=dict(job,release=oldRelease,duplicates=partial,hashes={p.name:m.digest(p) for p in work.glob('*/*')})
    assert d.edition_preview(candidate,lib.albums)['unconfirmed']==0
    with patch.object(acoustic,'check',return_value=('missing',None)):
        try:
            d.edition_preview(candidate,lib.albums)
            assert False
        except ValueError as exc:
            assert 'équivalent audio' in str(exc)
    for path in (work/'opus').glob('*.opus'):
        shutil.copyfile(existing,path)
        tags=OggOpus(path)
        tags.update(dict(tracknumber=path.stem,tracktotal='2',title=f'New {path.stem}',musicbrainz_albumid=release))
        tags.save()
        hashes[path.name]=m.digest(path)
    s.save(job)
    def post(url,**data):
        return cli.post(url+ident,auth=('admin',s.password.decode()),headers={'X-SupraBox':s.token},
                        data=dict(version=d.token(hits),**data))
    def preview():
        res=post('/edition-preview/')
        assert res.status_code==200,res.data
        assert res.json['oldCount']==1 and res.json['newCount']==2
        assert any(r['state']=='added' for r in res.json['rows'])
        assert existing.is_file() and not (m.LIBRARY/'Artist/Other').exists()
        return res.json['ticket']
    with lib.operations,patch.dict(lib.state,indexing='Empreintes en arrière-plan · 5 / 50'):
        busy=post('/edition-preview/')
        assert busy.status_code==409 and busy.json['busy'] and '5 / 50' in busy.json['error']
    endpoint='/action/edition/'
    assert post(endpoint,ticket='fake',confirm='edition').status_code==409
    ticket=preview()
    assert post(endpoint,ticket=ticket).status_code==409
    assert post(endpoint,ticket=ticket,confirm='edition').status_code==204
    assert post(endpoint,ticket=ticket,confirm='edition').status_code==409
    with patch.object(trash,'days',trash.days+1):
        assert s.step() and existing.exists() and s.jobs()[0]['status']=='review',s.jobs()[0]['phase']
    ticket=preview()
    assert post(endpoint,ticket=ticket,confirm='edition').status_code==204
    before={r['id'] for r in trash.summary()}
    with patch('jelly.notify'),patch('library_ui._resume'):
        assert s.step() and not existing.exists(),s.jobs()[0]['phase']
    backup,=[r for r in trash.summary() if r['id'] not in before]
    assert len(backup['files'])==1 and master.is_file()
    trash.restore(backup['id'],print)
    assert m.digest(existing)==original and m.matches(m.LIBRARY/'Artist/Other',job,'opus')
    assert m.matches(m.ARCHIVE/'Artist/Other',job,'flac')
    print('Voluntary edition preview, confirmation, stale retention, restore OK')
print('Cross-edition review, stale approval, trash, restore and live-module audit OK')
