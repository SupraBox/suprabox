"""Offline regression for discovery, with disposable synthetic audio."""
import tempfile
from pathlib import Path
from unittest.mock import patch
import session_fixture
import server, discovery as d, community as c, library_ui as lib, pipeline as m, trash
from test_community import rid,rec

aid='00000000-0000-4000-8000-000000000003'
gid='00000000-0000-4000-8000-000000000004'
with patch('personal_access.account',return_value='account-a') as account, tempfile.TemporaryDirectory() as tmp:
    for name in ('STATE','LIBRARY','ARCHIVE','INBOX'):
        path=Path(tmp)/name
        path.mkdir()
        setattr(m,name,path)
    c.init()
    master=m.ARCHIVE/'source.flac'
    opus=m.LIBRARY/'song.opus'
    other=m.LIBRARY/'folder.jpg'
    other.write_bytes(b'keep')
    args=[]
    for k,v in dict(artist='Demo Artist',title='Demo Song',album='Demo Album',musicbrainz_albumid=rid,
                    musicbrainz_albumartistid=aid,musicbrainz_trackid=rec,musicbrainz_releasegroupid=gid).items():
        args+=['-metadata',k+'='+v]
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=frequency=340:duration=4',*args,master])
    m.run(['ffmpeg','-loglevel','error','-i',master,'-c:a','libopus',opus])
    lib.refresh()
    assert d.artists()=={aid:'Demo Artist'}
    saved=m.digest(opus)
    first=next(iter(lib.albums.values()))
    c.store('chart:2026-01',[dict(artist='DEMO ARTIST',title='Demo Album (Remastered)',rank=1)])
    c.store('disc:'+aid,{gid:dict(gid=gid,title='Demo Album',kind='Album'),rid:dict(gid=rid,title='Other',kind='Album')})
    server.password=b'test'
    client=server.app.test_client()
    auth=('admin','test')
    def post(path,**kwargs):
        return client.post(path,json=kwargs,auth=auth,headers={'X-SupraBox':server.token})
    assert client.get('/discover/list').status_code==401
    assert client.get('/discover/list?week=2026-01',auth=auth).json[0]['match']=='probable'
    assert [r['match'] for r in client.get('/discover/list',auth=auth).json]==['exact','missing']
    c.store('chart:2026-02',[dict(artist='Demo Artist',title=name,rank=i+1)
                              for i,name in enumerate(['Demo Album','Other','Unknown'])])
    def covers():
        return client.get('/discover/list?week=2026-02',auth=auth).json
    local,cached,unknown=covers()
    assert local['cover']=='/collection/cover/'+first['cover']
    art='/discover/art/plugin.example/'+'a'*64
    c.store('weekly:plugin.example:2026-03',dict(provider='Example',country='FR',albums=[
        dict(artist='Demo Artist',title='Demo Album',rank=1,gid=None,cover=art,previous=None)]))
    replacement=client.get('/discover/list?source=plugin.example&week=2026-03',auth=auth).json[0]
    assert replacement['cover']==local['cover'] and replacement['fallbackCover']==art
    assert cached['cover'].endswith('/'+rid+'/front-250') and not cached.get('gid')
    assert unknown.get('cover') is None
    with patch.object(d,'cached_artwork',return_value={}):
        assert covers()[1].get('cover') is None
    with patch.object(d.charts,'sources',return_value=[dict(id='plugin.demo',weeks=['2026-02'])]), \
            patch.object(d.charts,'listing',return_value=[unknown]),patch.object(d,'start',return_value=True) as start:
        assert post('/discover',action='artwork',source='plugin.demo',week='2026-02').status_code==202
        assert post('/discover',action='artwork',source='bad',week='2026-02').status_code==400
        assert start.call_args.args[1]==[unknown]
    hit=dict(id=rec,title='Unknown',**{'artist-credit':[dict(name='Demo Artist')],'primary-type':'Album'})
    with patch.object(c,'remote',return_value={'release-groups':[hit,dict(hit,id=gid)]}):
        assert d.find_artwork(unknown) is None
    with patch.object(c,'remote',return_value={'release-groups':[hit]}) as remote:
        d.search_artwork([unknown])
        remote.assert_called_once()
        assert covers()[2]['cover'].endswith('/'+rec+'/front-250')
    assert post('/discover',action='artists',artist='unknown').status_code==400
    assert post('/discover',action='mark',key='a'*32,value='ignored').status_code==202
    with patch('discovery.pages',return_value=[{'id':rec,'release-group':{'id':gid},'date':'2026-12-01'}]):
        assert d.reissues(aid,{gid:{'date':'2001-01-01'}})[0]['rid']==rec
    entry=client.get('/discover/list',auth=auth).json[0]
    key=d.ps.prefix('local',account_key='account-a')+'mark:'+entry['mark']
    assert post('/discover',action='mark',key=entry['mark'],gid=gid,value='later').status_code==202
    assert c.get(key)=='later'
    c.store('account:b:mark:'+entry['mark'],'favorite')
    c.store('account:c:mark:'+entry['mark'],'ignored')
    c.store('account:d:mark:'+entry['mark'],'later')
    d.imported([])
    d.imported([dict(artist='Demo Artist',album='Demo Album',groupId=rid)])
    assert c.get(key)=='later'
    c.store('account:d:mark:'+entry['mark'],'later')
    d.imported(first['files'])
    assert c.get(key) is None and c.get('account:d:mark:'+entry['mark']) is None
    assert c.get('account:b:mark:'+entry['mark'])=='favorite'
    assert c.get('account:c:mark:'+entry['mark'])=='ignored'
    url='/collection/remove/'+first['id']
    choice=dict(version=trash.version(first),files=[f['id'] for f in first['files'] if f['root']=='library'])
    assert post(url,**choice).status_code==400
    choice['confirm']=True
    assert post(url,**dict(choice,version='old')).status_code==409
    assert post(url,**dict(choice,files=['../other'])).status_code==409
    with patch.object(lib,'writable',return_value=False):
        assert post(url,**choice).status_code==403
    def sync(t):
        t._target(*t._args)
    with patch('threading.Thread.start',sync),patch('library_ui.jelly.notify') as notify:
        assert post(url,**choice).status_code==202
        assert master.exists() and not opus.exists() and other.exists(),lib.state
        assert notify.call_args.args[1]=='Deleted'
        job=client.get('/collection/trash',auth=auth).json[0]
        restore='/collection/recover/'+job['id']
        opus.write_bytes(b'new')
        assert post(restore,confirm=True).status_code==202
        assert opus.read_bytes()==b'new' and trash.summary()
        opus.unlink()
        assert post(restore,confirm=True).status_code==202
        assert m.digest(opus)==saved and not trash.summary(),lib.state
        assert notify.call_args.args[1]=='Created'
        assert post(url,**choice).status_code==409
        both=lib.albums[first['id']]
        assert post(url,version=trash.version(both),confirm=True,files=[f['id'] for f in both['files']]).status_code==202
        assert not master.exists() and not opus.exists() and other.exists()
        assert post('/collection/recover/'+trash.summary()[0]['id'],confirm=True).status_code==202
        assert master.exists() and m.digest(opus)==saved
    print('Discovery matching, artist IDs, reissues, explicit confirmation, stale state, read only, trash, restore, conflict and Jellyfin OK')
