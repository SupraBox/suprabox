"""Rotation and local scheduling, synthetic inventory and private snapshots only."""
from datetime import date, datetime, timezone
from pathlib import Path
import tempfile
import time
from unittest.mock import patch

import catalog
import pipeline
import playlist_profiles as src
import session_fixture
import server

tracks = [dict(fileId=k,artist=k,title=k,energy=60,playable=True,recordingId=k,
               durationMs=180000,familyApproved=True,traits=set()) for k in 'abcdefghij']
tracks[-1]['familyApproved'] = False
tracks[-2]['added'] = time.time()-60
tracks[-3]['explicit'] = True
name = 'Route en famille'
base = '/api/playlists'
client = server.app.test_client()
auth = ('admin','test')
server.password = b'test'
headers = {'X-SupraBox':server.token}


def post(route, **kw):
    return client.post(base+'/'+route,json=kw,headers=headers,auth=auth)


def index():
    return client.get(base,auth=auth).json


def ids(draft):
    return [t['fileId'] for t in draft['tracks']]


def ref(draft):
    return {k:draft[k] for k in ('draftId','revision')}


with patch('personal_access.account',return_value='account-a') as account, tempfile.TemporaryDirectory() as tmp, patch.object(pipeline,'STATE',Path(tmp)), \
     patch.object(src,'inventory',return_value=tracks), patch.dict(server.app.config), \
     patch.object(src.personal,'profiles',return_value={'local':'Local','u':'U','v':'V'}), \
     patch.object(src.jelly_config,'connection',return_value=dict(url='fake',key='test',users={'u':'U','v':'V'})):
    scope = dict(actor='browser-A',profileIds=['u'])
    server.app.config.update(PLAYLIST_ACCESS=lambda:scope,PLAYLIST_OWNER_SESSION=lambda:None)
    assert index()['localOnly'] and [p['id'] for p in index()['profiles']]==['u','local']
    server.app.config['PLAYLIST_OWNER_SESSION'] = lambda:dict(owner='u')
    assert not index()['localOnly']
    labels = dict(title='Ma route',description='En famille')
    first = post('preview',**labels,name=name,profileIds=['local'],count=3,pinned=['b'],excluded=['d']).json
    assert ids(first)==['b','a','c']
    key = ref(first)
    assert post('renew',**key).status_code==409
    assert post('save',**key).status_code==200
    for bad in (-1,101,False,0.5,'100',None):
        assert post('renew',**key,discovery=bad).status_code==400
    assert post('weekly',**key,enabled=True,weekday=date.today().weekday(),discovery=100).status_code==204
    assert key['draftId'] in index()['weekly']
    scheduled = post('weekly',**key,check=True).json
    assert ids(scheduled)==['b','i','e'],scheduled
    assert post('weekly',**key,check=True).status_code==204
    assert post('weekly',**key,enabled=False).status_code==204
    assert post('weekly',**key,check=True).status_code==204
    assert post('renew',**key,discovery=0).json['rotation']==dict(kept=3,added=0,removed=0)
    half = post('renew',**key).json
    for draft in (first,index()['drafts'][0],scheduled,half):
        assert draft['name']==name and all(draft[k]==v for k,v in labels.items())
    assert half['rotation']==dict(kept=2,added=1,removed=1)
    assert 'Ajout récent' in str(half)
    full = post('renew',**key,discovery=100).json
    assert ids(full)==['b','i','e'] and full['rotation']==dict(kept=1,added=2,removed=2)
    assert index()['drafts']==[first]
    account.return_value='account-b'
    assert post('renew',**key).status_code==409
    account.return_value='account-a'
    tracks[1]['familyApproved']=False
    assert post('renew',**key).status_code==400
    tracks[1]['familyApproved']=True
    assert post('save',**ref(half)).status_code==409
    assert post('save',**ref(full)).json==full
    assert post('renew',**key).status_code==409
    manual = post('preview',name=name,profileIds=['local'],count=3,order=['a','b']).json
    assert post('save',**ref(manual)).status_code==200
    assert len(ids(post('renew',**ref(manual)).json))==2
    assert post('weekly',**ref(manual),enabled=True,weekday=date.today().weekday()).status_code==204
    assert post('weekly',**ref(manual),check=True).status_code==409
    scope.update(profileIds=['u','v'],consents={'u':['u','v'],'v':['u','v']})
    snapshot = dict(updated=time.time(),server='fake',files={
        k:dict(itemId=k,plays=1,favorite=k in 'ei',rejected=False,lastPlayed=time.time() if k=='i' else None)
        for k in 'abcdefghij'})
    original_get = src.community.get
    def profile_snapshot(key, *args, **kwargs):
        return snapshot if key.endswith('playlistTracks') else original_get(key,*args,**kwargs)
    with patch.object(src.community,'get',side_effect=profile_snapshot):
        group = post('preview',name=name,profileIds=['u','v'],count=2).json
        assert post('save',**ref(group)).status_code==200
        assert post('weekly',**ref(group),enabled=True,weekday=2).status_code==403
        rotated = post('renew',**ref(group),discovery=50).json
        assert 'e' in ids(rotated) and 'i' not in ids(rotated)
        assert 'Favori' not in str(rotated) and 'écouté' not in str(rotated)
        scope['consents'].pop('v')
        assert post('renew',**ref(group)).status_code==403
    with patch.dict('os.environ',JELLYFIN_MUSIC_PATH='/music'):
        rows = [('Audio',dict(Id='x',Path='/music/x',UserData=dict(
            LastPlayedDate=datetime.now(timezone.utc).isoformat())))]
        item = src.capture(rows,dict(url='fake'),time.time())['files'][catalog.key('library/x')]
        assert abs(item['lastPlayed']-time.time())<10
        assert src.played_at('bad') is None
print('Renouvellement, session, famille, rotation, enregistrement et rythme hebdomadaire OK')

# A saved selection survives January 1. Only a new generation applies the new cut-off.
import json
import playlist_ui as ui
import ha_player

class January(date):
    @classmethod
    def today(cls):
        return cls(2027,1,1)

with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline,'STATE',Path(tmp)), \
        server.app.test_request_context(), patch.object(ui,'date',January):
    from flask import g
    actor=ha_player.personal_access._key('test')
    g.playlist_scope=dict(accountKey=actor,profileIds=['local'])
    sample=[dict(t,genres={'rap'},originalYear=y) for t,y in zip(tracks,(2020,2024))]
    options=dict(name='Hip-hop moderne',profileIds=['local'],count=2)
    result=ui.calculate(dict(options,order=['a','b']),sample,selection_year=2026)
    result.update(draftId='a'*32,revision=1)
    original=json.dumps([options,result])
    created=int(datetime(2026,12,31,12).timestamp())
    with ui.database() as (db,key):
        db.execute('INSERT INTO drafts VALUES (?,?,?,1,?,?)',(actor,result['draftId'],1,created,original))
    with patch.object(ui,'local_inventory',return_value=sample):
        assert ha_player._playlists('test','a'*32+'.1')==['a','b']
        assert ids(ui.load_draft('a'*32,1))==['a','b']
        assert ids(ui.rotation('a'*32,1,original,100).json)==['b']
    try:
        ui.checked(original,sample[1:],created)
    except ValueError:
        pass
    else:
        raise AssertionError('Missing recording accepted')
print('Rollover: HA, saved tracks, renewal and missing track checks OK')
