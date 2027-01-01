"""Offline regression for metadata choices, collisions, rollback, restore and Jellyfin."""
import tempfile
import time
import uuid
from pathlib import Path
from unittest.mock import patch
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import session_fixture
import server as s
import library_ui as lib
import pipeline as m
import corrections as c
import audio_health

with tempfile.TemporaryDirectory() as tmp:
    for label in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        p=Path(tmp)/label
        p.mkdir()
        setattr(m,label,p)
    m.TARGET='direct'
    s.password=b'test'
    cli=s.app.test_client()
    auth=('admin','test')
    def post(path,status=200,**body):
        response=cli.post('/corrections/'+path,json=body,headers={'X-SupraBox':s.token},auth=auth)
        assert response.status_code==status,(response.status_code,response.data[:200])
        return response.json if response.data else None
    def wait():
        deadline=time.monotonic()+25
        while lib.state['busy']:
            assert time.monotonic()<deadline
            time.sleep(.02)
    assert cli.get('/corrections/history').status_code==401
    assert cli.post('/corrections/apply',auth=auth,json={}).status_code==403
    original={}
    releases={}
    for n in (1,2):
        rid,track,rec=[str(uuid.uuid4()) for _ in range(3)]
        master=m.ARCHIVE/str(n)/'02 Track 2.flac'
        opus=m.LIBRARY/str(n)/'02 Sdk.opus'
        master.parent.mkdir()
        opus.parent.mkdir()
        m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',f'sine=frequency={330*n}:duration=8',master])
        m.run(['ffmpeg','-loglevel','error','-i',master,'-c:a','libopus',opus])
        for path,a,title in [(master,FLAC(master),'Track 2'),(opus,OggOpus(opus),'Sdk')]:
            a.update(dict(title=title,artist='Artist',album='Demo '+str(n),tracknumber='2',discnumber='1',
                musicbrainz_albumid=rid,musicbrainz_trackid=rec,musicbrainz_releasetrackid=track,
                replaygain_track_gain='-3 dB',custom='keep'))
            a.save()
            original[path]=m.digest(path)
        releases[rid]=dict(id=rid,title='Demo '+str(n),date='2026',media=[dict(position=1,tracks=[
            dict(position=2,id=track,title='Sdk',recording=dict(id=rec))])])
    lib.refresh()
    assert len(lib.albums)==2
    for a in lib.albums.values():
        assert a['genericTitles']==1 and a['evidence']['titleMismatches']==1
    aid=next(iter(lib.albums))
    f=lib.albums[aid]['files'][0]
    edition=releases[f['release']]
    edition['media'][0]['tracks'][0]['length']=8000
    edition['label-info']=[{'label':{'name':'Epic'},'catalog-number':'EK 80207'}]
    url='/collection/editions/album/'+aid
    assert cli.get(url).status_code==401
    with patch.object(c.community,'remote',return_value={'count':1,'releases':[edition]}):
        hit=cli.get(url,auth=auth).json['rows'][0]
        assert hit['catalog']=='EK 80207' and hit['label']=='Epic'
    with patch.object(c.community,'remote',return_value={'count':51,'releases':[edition]}) as remote:
        group=str(uuid.uuid4())
        with patch.dict(f,groupId=group):
            result=cli.get(url+'?regions=FR,XE,XW&offset=50',auth=auth).json
            params=remote.call_args.kwargs['params']
            assert params['query']==f'rgid:{group} AND (country:FR OR country:XE OR country:XW)'
            assert params['offset']==50 and result['total']==51
            cli.get(url,auth=auth)
            assert remote.call_args.kwargs['params']['release-group']==group
        cli.get(url+'?q=Test&regions=XE',auth=auth)
        assert remote.call_args.kwargs['params']['query'].endswith(' AND (country:XE)')
        cli.get(url+'?q=Test',auth=auth)
        assert 'country:' not in remote.call_args.kwargs['params']['query']
        assert cli.get(url+'?regions=FR+OR+JP',auth=auth).status_code==400
    with patch.object(c.community,'remote',return_value=edition):
        hit=cli.get(url+'?release='+edition['id'],auth=auth).json
        assert hit['scores']=={'FLAC':60,'Opus':100},hit
    issues=[]
    audio_health._tags(master,issues)
    assert 'Titre générique à vérifier' in issues
    def compare():
        with patch.object(c.community,'remote',side_effect=lambda source,url,**kw:releases[url.split('/')[-1]]):
            return [post('compare',id=k,online=True) for k in lib.albums]
    def plan(**opts):
        return [dict(dict(key=a['key'],source='Opus',target='FLAC',fields=['title'],rename=True),**opts)
                for a in compare()]
    def run(action,key):
        post(action,202,key=key,confirm=True)
        wait()
    lyric=master.with_suffix('.lrc')
    lyric.write_text('[00:01.00] Test')
    original[lyric]=m.digest(lyric)
    choices=plan()
    choices[0]['choices']={'0/title':'MusicBrainz'}
    occupied=master.with_name('02 - Sdk.flac')
    occupied.write_bytes(b'other')
    post('simulate',400,selections=choices)
    occupied.unlink()
    job=post('simulate',selections=choices)
    assert len(job['items'])==3 and sum(r['updates']=={'title':['Sdk']} for r in job['items'])==2
    assert all(m.digest(p)==d for p,d in original.items())
    post('apply',400,key=job['key'])
    with patch.object(lib,'plan',dict(kind='retag-opus',name='(Re)belle')):
        reason=post('apply',409,key=job['key'],confirm=True)['error']
        assert 'Tags Opus' in reason and '(Re)belle' in reason and 'Examiner les fichiers' in reason
    with patch.object(c.batch,'running',True):
        post('apply',409,key=job['key'],confirm=True)
    with patch.object(lib.catalog,'scan',wraps=lib.catalog.scan) as scan, patch.object(lib.catalog,'read',wraps=lib.catalog.read) as read:
        run('apply',job['key'])
        scan.assert_not_called()
        assert {call.args[0] for call in read.call_args_list}=={c.paths(r)[1] for r in job['items'] if not r.get('lyrics')}
    assert any(f['title']=='Sdk' and f.get('fp') for f in lib.data['files'].values() if f['root']=='archive')
    assert not lib.state['error'],lib.state
    assert not lyric.exists() and m.digest(occupied.with_suffix('.lrc'))==original[lyric]
    assert not master.exists() and FLAC(occupied)['title']==['Sdk']
    assert FLAC(occupied)['custom']==['keep'] and FLAC(occupied)['replaygain_track_gain']==['-3 dB']
    assert cli.get('/corrections/history',auth=auth).json[0]['status']=='applied'
    details=cli.get('/corrections/history/'+job['key'],auth=auth).json['items']
    assert any(item['before']=={'title':['Track 2']} and item['updates']=={'title':['Sdk']} for item in details)
    backup=cli.get('/api/backups',auth=auth).json
    assert backup['days']==30 and backup['bytes']>0
    first=next(a for a in backup['jobs'][0]['albums'] if 'Demo 1' in a['name'])
    post('restore',400,key=job['key'],confirm=True,ids=[])
    post('restore',202,key=job['key'],confirm=True,ids=[first['id']])
    wait()
    assert not lib.state['error'] and occupied.exists() and (m.ARCHIVE/'1'/'02 Track 2.flac').exists()
    assert sum(a['restored'] for a in cli.get('/api/backups',auth=auth).json['jobs'][0]['albums'])==1
    post('restore',400,key=job['key'],confirm=True,ids=[first['id']])
    saved=occupied.read_bytes()
    occupied.write_bytes(b'external')
    run('restore',job['key'])
    assert lib.state['error'] and occupied.read_bytes()==b'external'
    occupied.write_bytes(saved)
    with patch.object(lib.catalog,'scan',wraps=lib.catalog.scan) as scan:
        run('restore',job['key'])
        scan.assert_not_called()
    assert not lib.state['error'] and all(m.digest(p)==d for p,d in original.items())
    broken=post('simulate',selections=plan(rename=False))
    install=c.install
    def fail(source,dst,expected):
        if source.name=='1' and source.parent.name.startswith('tmp'):
            raise OSError('injected')
        install(source,dst,expected)
    with patch.object(c,'install',side_effect=fail):
        run('apply',broken['key'])
    assert lib.state['error'] and all(m.digest(p)==d for p,d in original.items())
    job=post('simulate',selections=plan(source='MusicBrainz',target='Opus',fields=['date'],rename=False))
    with patch.object(c.jelly,'notify') as notify:
        run('apply',job['key'])
        assert not lib.state['error'],lib.state
        assert OggOpus(opus)['date']==['2026'] and notify.call_args.args[1]=='Modified'
        run('restore',job['key'])
    assert all(m.digest(p)==d for p,d in original.items())
    # Protect interrupted writes and retain the history when files expire.
    directory=c.folder()/job['key']
    journal=c.json.loads((directory/'journal.json').read_text())
    journal['status']='restoring'
    c.save(journal)
    future=time.time()+31*86400
    with patch('backups.time.time',return_value=future):
        assert s.backups.purge('expired')['bytes']>0 and (directory/'0').exists()
    journal['status']='restored'
    c.save(journal)
    with patch('backups.time.time',return_value=future):
        assert s.backups.purge('expired')['bytes']==0
    assert (directory/'journal.json').exists() and not (directory/'0').exists()
    assert all(m.digest(p)==d for p,d in original.items())
    manual=plan(source='keep',choices={'0/title':'manual'},titles={'0':'Correction locale'},rename=False)
    post('simulate',400,selections=[dict(manual[0],titles={'0':'  '})])
    post('simulate',400,selections=[dict(manual[0],fields=['artist'],choices={'0/artist':'manual'})])
    job=post('simulate',selections=manual)
    run('apply',job['key'])
    assert FLAC(master)['title']==['Correction locale'] and FLAC(master)['musicbrainz_albumid']==[rid]
    run('restore',job['key'])
    assert all(m.digest(p)==d for p,d in original.items())
    # Generic placeholder must never replace a real title.
    post('simulate',400,selections=plan(source='FLAC',target='Opus',rename=False))
    job=post('simulate',selections=plan())
    opus.touch()
    run('apply',job['key'])
    assert lib.state['error'] and master.exists()
    print('Corrections FLAC et Opus, lot, conflits, arrêt simulé, restauration et notifications OK')
    uid,guest=str(uuid.uuid4()),str(uuid.uuid4())
    for path,artist in [(master,"Demo' V"),(opus,'Demo’V')]:
        tags=c.mutagen.File(path)
        tags.update(dict(albumartist=artist,musicbrainz_albumartistid=uid,artist=artist+' & Guest',
                         musicbrainz_artistid=[uid,guest]))
        tags.save()
    lib.refresh()
    saved={p:m.digest(p) for p in (master,opus)}
    groups=post('compare',artists=True)['artists']
    assert len(groups)==1 and groups[0]['id']==uid
    post('simulate',400,artist=dict(id=guest,name='Demo’V'))
    post('simulate',400,artist=dict(id=uid,name='Forged'))
    job=post('simulate',artist=dict(id=uid,name='Demo’V'))
    assert len(job['items'])==1 and job['items'][0]['updates']==dict(albumartist=['Demo’V'],artist=['Demo’V & Guest'])
    assert all(m.digest(p)==d for p,d in saved.items())
    run('apply',job['key'])
    assert FLAC(master)['artist']==['Demo’V & Guest'] and FLAC(master)['musicbrainz_artistid']==[uid,guest]
    run('restore',job['key'])
    assert all(m.digest(p)==d for p,d in saved.items())
    print('Harmonisation, invités, restauration OK')
