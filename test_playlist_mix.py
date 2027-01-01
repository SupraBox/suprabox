"""Private background generation, fallback, filters and reversible label edits."""
from pathlib import Path
import tempfile
from threading import Event
import time
from unittest.mock import patch

import community
import ollama_client
import pipeline
import playlist_ui
import session_fixture
import server

cfg = dict(enabled=True, url='http://ollama:11434', model='demo:9b')
name = 'Rap d’anthologie'
tracks = [dict(fileId=str(i),artist='A'+str(i),title='Secret '+str(i),playable=True,
               genres=['rap'],styles=['Rap'],traits=set(),durationMs=210000,
               bpm=125 if i<28 else 85,energy=60 if i%2 else 90,originalYear=1991 if i<18 else 2007) for i in range(32)]
release = Event()
calls = []

def generate(text, schema, config):
    assert config == cfg and 'Secret' not in text and 'fileId' not in text
    calls.append(text)
    assert release.wait(5)
    if 'include' in schema['properties']:
        assert 'douze titres' in text
        return dict(name=name,unsupported=False,include=[],exclude=[],artists=[],avoidArtists=[],
                    clean=False,energyMax=None,energyMin=70,yearMin=1990,yearMax=1999,count=12,
                    bpmMin=None,bpmMax=None)
    assert set(schema['required'])=={'title','description'}
    return dict(title='Premières rimes',description='Rap de ma collection')

with patch('personal_access.account',return_value='account-a') as account, tempfile.TemporaryDirectory() as tmp, patch.object(pipeline,'STATE',Path(tmp)), \
     patch.object(playlist_ui,'local_inventory',return_value=tracks), \
     patch.object(ollama_client,'config',return_value=cfg), \
     patch.object(ollama_client,'generate',side_effect=generate) as provider:
    community.init()
    server.password=b'test'
    auth=('admin','test')
    client=server.app.test_client()
    other=server.app.test_client()
    base='/api/playlists'
    def post(path,who=client,**kw):
        account.return_value='account-b' if who is other else 'account-a'
        return who.post(base+'/'+path,json=kw,headers={'X-SupraBox':server.token},auth=auth)
    def home():
        account.return_value='account-b' if client is other else 'account-a'
        return client.get(base+'/home',auth=auth).json
    def wait(fn):
        for _ in range(500):
            data=fn()
            if not data['pending']:
                return data
            time.sleep(.01)
        raise AssertionError('timeout')
    assert client.get(base+'/home').status_code==401
    assert client.post(base+'/compose',auth=auth,json={}).status_code==403
    assert post('compose',profileIds=['private'],prompt='test').status_code==403
    assert post('compose',profileIds=['local'],prompt=' ').status_code==400
    assert home()['pending']
    for _ in range(100):
        if calls: break
        time.sleep(.01)
    assert home()['suggestions'][0]['name']==name
    release.set()
    assert wait(home)['suggestions'][0]['title']=='Premières rimes'
    assert not home()['pending'] and len(calls)==1
    compose=lambda:post('compose',profileIds=['local'],prompt='douze titres de rap des années 90, énergie minimale 70').json
    plan=wait(compose)['plan']
    assert compose()['plan']==plan and len(calls)==2
    criteria={k:plan[k] for k in ('yearMin','yearMax','energyMin')}
    options=dict(name=name,profileIds=['local'],filters=criteria,count=plan['count'],title=plan['title'])
    assert post('preview',**dict(options,filters={'yearMin':True})).status_code==400
    first=post('preview',**options).json
    assert len(first['tracks'])==9 and all(int(t['fileId']) in range(0,18,2) for t in first['tracks'])
    assert post('save',**first).status_code==200
    updated=dict(first,title='Mon rap',description='Ma sélection')
    assert post('label',other,**updated).status_code==409
    draft=post('label',**updated).json
    assert draft['tracks']==first['tracks'] and draft['title']=='Mon rap'
    assert client.get(base,auth=auth).json['drafts']==[first]
    assert post('save',**draft).status_code==200
    renewed=post('renew',**draft).json
    assert renewed['filters']==criteria and renewed['title']=='Mon rap'
    assert all(int(t['fileId']) in range(0,18,2) for t in renewed['tracks'])
    def structured(text,schema,config):
        assert 'Secret' not in text and 'fileId' not in text
        assert 'Rap' in schema['properties']['include']['items']['enum']
        return dict(name='Sélection de ma bibliothèque',unsupported=False,include=['Rap'],
                    exclude=['instrumental'],artists=[],avoidArtists=['A2'],clean=False,
                    bpmMin=110,bpmMax=140,energyMax=75,energyMin=None,yearMin=None,yearMax=None,count=12)
    provider.side_effect=structured
    prompt='12 titres de rap tranquille entre 110 et 140 BPM, épargne-moi les instrumentaux et A2'
    parsed=wait(lambda:post('compose',profileIds=['local'],prompt=prompt).json)['plan']
    filters={k:v for k,v in parsed.items() if k in playlist_ui.playlist_dates.FILTERS}
    special=post('preview',name=parsed['name'],profileIds=['local'],filters=filters,count=12).json
    assert len(special['tracks'])==12 and all(int(t['fileId'])<28 and int(t['fileId'])%2 for t in special['tracks'])
    assert post('save',**special).status_code==200
    assert post('renew',**special).json['filters']==filters
    assert post('preview',**dict(options,filters={'exclude':'rap'})).status_code==400
    provider.side_effect=ValueError('secret error')
    cfg['model']='unavailable'
    fallback=wait(home)
    assert fallback['suggestions'] and 'secret error' not in str(fallback)
    local=wait(compose)['plan']
    assert local['fallback'] and local['name']==name and local['count']==12
    assert (local['yearMin'],local['yearMax'],local['energyMin'])==(1990,1999,70)
    assert 'secret error' not in str(local)
    pair = [dict(t,artist=str(i%2),originalYear=None,releaseYear=1996 if i<18 else 2007)
            for i,t in enumerate(tracks)]
    with patch.object(playlist_ui,'local_inventory',return_value=pair):
        dated = post('preview',**dict(options,filters=dict(yearMin=1990,yearMax=1999))).json
        picked = dated['tracks']
        assert len({t['fileId'] for t in picked})==len(picked)==12
        assert all(a['artist']!=b['artist'] for a,b in zip(picked,picked[1:]))
        assert all('Année d’édition · 1996' in t['reasons'] for t in picked)
        assert any('12/12' in w for w in dated['warnings'])
        assert any('deux titres' in w for w in dated['warnings'])
        assert len(post('preview',**dict(options,filters={})).json['tracks'])==4
    cfg['enabled']=False
    assert not home()['pending'] and home()['suggestions'][0]['name']==name
    assert not client.get(base,auth=auth).json['aiEnabled']
print('Dashboard, cache, accès, filtres, édition, rotation et repli OK')
