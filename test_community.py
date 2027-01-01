"""Offline storage, provider isolation and authenticated refresh."""
import tempfile
from pathlib import Path
from unittest.mock import patch
import session_fixture
import server,community as c,library_ui as lib,pipeline as m

rid='00000000-0000-4000-8000-000000000001'
rec='00000000-0000-4000-8000-000000000002'
album=dict(id='test',artist='Demo Artist',album='Demo Album',files=[dict(id=str(n),root='archive',codec='FLAC',stamp=[1,2,3,4],release=rid,recording=rec) for n in range(2)])
def fake(source,url,**kwargs):
    if source=='mb':
        if '/release-group/' in url:
            assert kwargs['params']['inc']=='ratings'
            return dict(id='group',rating={'value':4.6,'votes-count':83})
        return {'release-group':dict(id='group'),
                'relations':[dict(url=dict(resource='https://music.amazon.fr/albums/B012345678?x=3'))]}
    if source=='lb':
        field=list(kwargs['json'])[0]
        return [{field[:-1]:kwargs['json'][field][0],'total_listen_count':442,'total_user_count':18}]
    raise AssertionError(source)


if __name__=='__main__':
    with tempfile.TemporaryDirectory() as tmp:
        m.STATE=Path(tmp)
        c.init()
        with patch.object(c,'remote',side_effect=fake) as call:
            c.update(album,False,{})
            c.update(album,False,{})
            assert call.call_count==4
        c.store('album:'+rid,dict(plays=999))
        c.store('track:'+rec,dict(plays=999))
        c.cache.clear()
        c.init()
        assert c.get('album:'+rid) is None and c.get('track:'+rec) is None
        data=c.details(album,True)
        assert data['amazon']=='https://music.amazon.fr/albums/B012345678'
        assert data['rating']==4.6 and data['votes']==83 and data['lb']['listeners']==18
        assert data['tracks'][rec]['lb']['plays']==442
        assert not c.amazon({'relations':[dict(url=dict(resource='https://www.amazon.fr/dp/B012345678'))]})
        assert not c.amazon({'relations':[dict(url=dict(resource='https://music.amazon.fr.example.org/albums/B012345678'))]})
        with patch.object(c,'remote',side_effect=ValueError()):
            c.update(album,True,{})
        assert c.details(album,True)==data
        group_only=dict(album,files=[dict(release='',groupId='group')])
        assert c.details(group_only)['rating']==4.6
        conflict=dict(album,files=[dict(release=rid,groupId='other')])
        assert not c.details(conflict)['rating']
        with patch.object(c,'remote',return_value={'id':'group','rating':{'value':None,'votes-count':0}}):
            assert c.album_rating('group')==dict(rating=None,votes=0)
        server.password=b'test'
        client=server.app.test_client()
        lib.albums={'test':album}
        auth=('admin','test')
        assert client.post('/collection/community').status_code==401
        assert client.post('/collection/community',auth=auth).status_code==403
        detail=client.get('/collection/album/test',auth=auth).json
        assert detail['community']==data and detail['recode']=={}
        def sync(t):
            t._target(*t._args)
        with patch('threading.Thread.start',sync),patch.object(c,'remote',side_effect=fake):
            r=client.post('/collection/community',auth=auth,json={'action':'refresh','id':'test'},headers={'X-SupraBox':server.token})
            assert r.status_code==202 and r.json['done']==1
        print('Community data, cache, failure recovery, authorization OK')
