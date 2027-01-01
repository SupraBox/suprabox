"""Private temporary state only."""
from pathlib import Path
import tempfile,json,time
from unittest.mock import patch
import session_fixture
import server, discovery, community as c, pipeline as m, trash,preferences

with tempfile.TemporaryDirectory() as tmp:
    m.STATE=Path(tmp)
    m.INBOX=m.LIBRARY=m.ARCHIVE=m.STATE
    c.init()
    preferences.init()
    server.password=b'test'
    cli=server.app.test_client()
    auth=('admin','test')
    def post(changes,confirm=False):
        return cli.post('/preferences',json=dict(changes=changes,confirm=confirm),
                        auth=auth,headers={'X-SupraBox':server.token})
    assert cli.get('/preferences').status_code==401
    assert cli.post('/preferences',auth=auth).status_code==403
    assert preferences.values()['DUPLICATES']=='ask'
    import catalog
    assert preferences.bitrate_limits()=={'Opus':192,'MP3':256,'AAC':192,'Vorbis':192,'WMA':192}
    for bad in [63,321,True,128.5,'128',None]:
        assert post({'MIN_MP3_KBPS':bad}).status_code==400
    custom={'Opus':160,'MP3':224,'AAC':128,'Vorbis':144,'WMA':208}
    changes={preferences.BITRATE_KEYS[k]:v for k,v in custom.items()}
    files=[dict(codec=k,kbps=v-1,rate=44100,channels=2) for k,v in custom.items()]
    album=dict(files=files,flags={},lowRates={})
    with patch.dict(server.lib.albums,{'fixture':album}),patch('catalog.scan',side_effect=AssertionError):
        assert post(changes).status_code==200
        assert album['flags']=={'low':5}
        assert album['lowRates']=={k:v-1 for k,v in custom.items()}
        preferences.init()
        assert preferences.bitrate_limits()==custom
        for f in files:
            assert catalog.quality_flags(dict(f,kbps=f['kbps']+1))==[]
        for fmt in ['Windows Media Audio 9','WMA','MPEG-4 AAC LC','mp4a.40.2']:
            assert catalog.quality_flags(dict(files[0],codec=fmt,kbps=80))==['low']
        with patch.object(server.batch,'active',{'status':'review'}):
            assert post({'MIN_OPUS_KBPS':128}).status_code==409
        assert post({'MIN_MP3_KBPS':128}).status_code==200
        assert album['flags']=={'low':4}
    import tags
    settings=cli.get('/preferences',auth=auth).json
    with patch.dict('os.environ',DLNA_BASE_URL='192.168.10.8:8787',SUPRABOX_PLAYLIST_ORIGIN=''):
        assert preferences.describe()['localOrigin']=='http://192.168.10.8:8787'
        assert not preferences.local_allowed()
        assert post({'QUICK_CONNECT_LAN':True}).status_code==400
        assert post({'QUICK_CONNECT_LAN':True},True).status_code==200
        preferences.init()
        assert preferences.local_allowed()
        assert post({'QUICK_CONNECT_LAN':False}).status_code==200
        assert not preferences.local_allowed()
    with patch.dict('os.environ',DLNA_BASE_URL='http://example.org',SUPRABOX_PLAYLIST_ORIGIN=''):
        assert post({'QUICK_CONNECT_LAN':True},True).status_code==400
    assert settings['metadataRules'].keys()==tags.DEFAULT_POLICY.keys()
    assert all(settings['values'][k]==v for k,v in tags.DEFAULT_POLICY.items())
    for bad in ('remove',True,None,[]):
        assert post({'META_NAMES':bad}).status_code==400
    assert post({'META_IDS':'keep'}).status_code==400
    assert post({'META_GENRE':'keep','META_CREDITS':'reference'}).status_code==200
    c.cache.clear()
    c.init()
    preferences.init()
    assert tags.policy['META_GENRE']=='keep' and tags.policy['META_CREDITS']=='reference'
    assert preferences.values()['META_NAMES']=='reference'
    with patch.object(server.batch,'active',dict(status='review')):
        assert post(tags.DEFAULT_POLICY).status_code==409
    assert post(tags.DEFAULT_POLICY).status_code==200
    assert preferences.values()['MAINTENANCE_WORKERS']==3
    assert preferences.values()['MAINTENANCE_AUTO_RESUME'] is False
    assert post({'MAINTENANCE_WORKERS':0}).status_code==400
    assert post({'MAINTENANCE_WORKERS':9}).status_code==400
    assert post({'MAINTENANCE_WORKERS':True}).status_code==400
    assert post({'MAINTENANCE_AUTO_RESUME':1}).status_code==400
    assert post({'MAINTENANCE_WORKERS':6,'MAINTENANCE_AUTO_RESUME':True}).status_code==200
    assert preferences.values()['MAINTENANCE_WORKERS']==6
    assert preferences.values()['MAINTENANCE_AUTO_RESUME'] is True
    assert post({'DUPLICATES':'invalid'}).status_code==400
    assert post({'DUPLICATES':'better'}).status_code==400
    assert post({'DUPLICATES':'better'},True).status_code==200
    assert preferences.values()['ACCENT']=='green'
    assert post({'ACCENT':'pink'}).status_code==400
    for accent in ('orange','red','blue','violet','green'):
        assert post({'ACCENT':accent}).status_code==200
        preferences.init()
        assert f'data-default-accent="{accent}"'.encode() in cli.get('/library',auth=auth,headers={'Accept':'text/html'}).data
    assert post({'THEME':'invalid'}).status_code==400
    assert post({'THEME':'light'}).status_code==200
    assert b'data-default-theme="light"' in cli.get('/library',auth=auth,headers={'Accept':'text/html'}).data
    assert post({'THEME':'dark'}).status_code==200
    assert post({'THEME':'auto'}).status_code==200
    assert b'data-default-theme="auto"' in cli.get('/library',auth=auth,headers={'Accept':'text/html'}).data
    assert post({'DELETE_ZIP_AFTER_EXTRACT':True}).status_code==400
    assert post({'DELETE_ZIP_AFTER_EXTRACT':True},True).status_code==200
    # An explicit value that matches today's default survives a changed image default.
    with patch.dict(preferences.DEFAULTS,DELETE_ZIP_AFTER_EXTRACT=False):
        assert post({'DELETE_ZIP_AFTER_EXTRACT':False}).status_code==200
    with patch.dict(preferences.DEFAULTS,DELETE_ZIP_AFTER_EXTRACT=True):
        c.cache.clear()
        c.init()
        preferences.init()
        assert not m.DELETE_ZIP
    assert post({'DELETE_ZIP_AFTER_EXTRACT':True},True).status_code==200
    assert post({'OPUS_KBPS':50}).status_code==400
    assert post({'TRASH_DAYS':True}).status_code==400
    assert post({'SUPRABOX_PASSWORD':'test'}).status_code==400
    assert post({'JELLYFIN_MUSIC_PATH':'../tmp'}).status_code==400
    assert post({'CLEAN_INPUT':True}).status_code==400 and not m.CLEAN
    assert post({'TRASH_DAYS':7}).status_code==400
    assert post(dict(TRASH_DAYS=7,OPUS_KBPS=224,STABILITY=90,ACOUSTID_MODE='off',
                     DISCOVERY_AUTO=True,COMMUNITY_AUTO=True,COMMUNITY_CACHE_DAYS=15),True).status_code==200
    assert server.delay==90 and m.KBPS==224 and m.MODE=='off'
    with server.lib.operations:
        assert post({'STABILITY':120}).status_code==409
    c.cache.clear()
    c.init()
    assert preferences.init()==90 and trash.days==7 and c.DAYS==15 and c.state['auto']
    assert preferences.values()['MAINTENANCE_WORKERS']==6 and preferences.values()['MAINTENANCE_AUTO_RESUME'] is True
    assert m.DELETE_ZIP and preferences.values()['THEME']=='auto'
    stamp=int(time.time())
    def job(key,age):
        p=trash.root()/(key*32)
        p.mkdir(parents=True)
        (p/'0').write_bytes(b'test')
        (p/'manifest.json').write_text(json.dumps(dict(time=stamp-age,album='Demo',artist='Demo',
            rows=[dict(root='library',rel='track.opus',stamp=[4,0,0,0])])))
        return p
    old=job('a',86400*8)
    fresh=job('b',86400)
    bad=job('c',86400*9)
    (bad/'extra').touch()
    trash.purge(stamp)
    assert not old.exists() and fresh.exists() and bad.exists()
    assert post({'TRASH_DAYS':0}).status_code==200
    trash.purge(stamp+30*86400)
    assert fresh.exists()
    with patch('discovery.start',return_value=True) as start:
        c.cache['weekly-run']=(stamp-6*86400,True)
        c.cache['discovery-run']=(stamp,True)
        discovery.scheduled_check()
        start.assert_not_called()
        c.cache['weekly-run']=(stamp-7*86400,True)
        discovery.scheduled_check()
        start.assert_called_once_with('chart')
        start.reset_mock()
        assert post({'CHARTS_ENABLED':False}).status_code==200
        discovery.scheduled_check()
        start.assert_not_called()
    print('Settings, weekly schedule, persistence, confirmation and retention OK')
