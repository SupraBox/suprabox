"""Offline dashboard contract, unique track rows, history and filesystem identities."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from mutagen.flac import FLAC
import catalog
import insights
import library_ui as lib
import pipeline as m
import session_fixture
import server


def track(name,codec,size,disc=1,n=1,**extra):
    return dict(id=name,codec=codec,root='archive' if codec=='FLAC' else 'library',
                stamp=[size,1],seconds=120,disc=disc,n=n,bits=16,rate=44100,kbps=200,**extra)


with TemporaryDirectory() as tmp:
    for key in ('STATE','ARCHIVE','LIBRARY','INBOX'):
        folder=Path(tmp)/key
        folder.mkdir()
        setattr(m,key,folder)
    server.password=b'synthetic'
    client=server.app.test_client()
    auth=('admin','synthetic')
    url='/collection/insights'
    assert client.get(url).status_code==client.get(url+'/albums').status_code==401
    assert client.get(url+'/tempo').status_code==401
    def get():
        res=client.get(url,auth=auth)
        assert res.status_code==200
        return res.json
    assert get()['series']==[] and get()['current']['health'] is None
    good={'state':'ok'}
    files=[track('a','FLAC',100,genre='Rock',audio=good,row='a'),
           track('b','Opus',20,genre='Rock',audio=good,row='a',n=9),
           track('c','FLAC',150,disc=2,genre='Rock',row='c'),
           track('d','Opus',30,disc=2,row='c'),track('e','MP3',11,n=0)]
    lib.albums={'one':dict(artist='Artist',year='1997',files=files),
                'two':dict(artist='ARTIST',year='',files=[track('f','Opus',25,genre='Jazz')])}
    lib.data=dict(time=100,files={f['id']:f for a in lib.albums.values() for f in a['files']})
    with patch('playlist_audio.cached_many',return_value={'a':dict(bpm=95,energy=60),'b':dict(bpm=90,energy=65),'d':dict(energy=70)}):
        graph=client.get(url+'/tempo',auth=auth).json
        assert graph==dict(total=4,points=[dict(album='one',artist='Artist',title='',bpm=95,energy=60,x=.5,y=.5)]),graph
    health=m.STATE/'health.json'
    health.write_text(json.dumps(dict(indexed=99,time=101,files=6,flagged=1)))
    insights.record(lib.data,lib.albums)
    with patch('insights.summarize',side_effect=AssertionError),patch('catalog.mutagen.File',side_effect=AssertionError):
        report=get()
        assert report==get()
    assert report['current']==dict(time=100,artists=1,albums=2,tracks=4,files=6,flacBytes=250,opusBytes=75,
                                   pairedFlacBytes=100,pairedOpusBytes=20,health=None)
    assert report['series']==[report['current']]
    for key,total in dict(genres=4,decades=2,formats=6,resolutions=2,bitrates=3).items():
        rows=report['breakdowns'][key]
        assert sum(r['count'] for r in rows)==total
        for row in rows:
            assert client.get(url+'/albums',query_string=dict(insight=key,label=row['label']),auth=auth).json
    assert client.get(url+'/albums?insight=genres&label=Jazz',auth=auth).json==['two']
    assert client.get(url+'/albums?insight=bad&label=Jazz',auth=auth).status_code==400
    with patch('storage.measure',return_value=('same',{},dict(used=10,total=20))):
        assert get()['storage']==[dict(root='/archive + /library',used=10,total=20)]
    with patch('storage.measure',side_effect=PermissionError):
        assert get()['storage']==[]
    health.write_text(json.dumps(dict(indexed=100,time=110.7,files=6,flagged=1)))
    insights.record(lib.data,lib.albums)
    assert get()['current']['health']==83
    assert [r['time'] for r in get()['series']]==[100,110]
    with patch.object(insights,'LIMIT',3):
        for stamp in (120,130,130,140):
            lib.data=dict(lib.data,time=stamp)
            insights.record(lib.data,lib.albums)
        insights.record(dict(lib.data,time=150,partial=True),lib.albums)
        insights.record(dict(lib.data,time=160,pending=['a']),lib.albums)
        insights._cached=None
        assert [p['time'] for p in get()['series']]==[120,130,140]
        assert get()['current']['health'] is None
    ambiguous=[track('x','FLAC',100,audio=good),track('y','FLAC',100,audio=good),track('z','Opus',20,audio=good)]
    c,_,_=insights.summarize(lib.data,{'x':dict(artist='X',files=ambiguous)})
    assert c['pairedFlacBytes']==c['pairedOpusBytes']==0
    sample=m.ARCHIVE/'tone.flac'
    m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i','sine=duration=1',sample])
    audio=FLAC(sample)
    audio['genre']='Classique; Piano'
    audio.save()
    lib.refresh()
    item=next(iter(lib.data['files'].values()))
    del item['genre']
    lib.refresh()
    assert get()['breakdowns']['genres']==[dict(label='Classique',count=1)]
    print('Indicateurs, filtres, historique, genres et volumes partagés OK')
