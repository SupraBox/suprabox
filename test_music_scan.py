"""Targeted Jellyfin scan after a relocation, without touching unrelated libraries."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch, Mock
import jelly
import pipeline as m

music=dict(CollectionType='music',Locations=['/data/music/'],ItemId='1'*32)
video=dict(CollectionType='movies',Locations=['/data/music'],ItemId='2'*32)
other=dict(CollectionType='music',Locations=['/data/music-other'],ItemId='3'*32)
with TemporaryDirectory() as tmp, patch.object(m,'STATE',Path(tmp)), \
        patch.dict(os.environ,JELLYFIN_URL='http://jellyfin:8096',JELLYFIN_API_KEY='test',JELLYFIN_MUSIC_PATH='/data/music'), \
        patch('jelly.requests.get') as get, patch('jelly.requests.post') as post:
    get.return_value.status_code=200
    get.return_value.json.return_value=[video,other,music]
    post.return_value.status_code=204
    with patch.object(jelly,'notifications',False):
        assert jelly.request_music_scan()=='Désactivé'
        assert not get.called
    assert 'demandée' in jelly.request_music_scan()
    assert post.call_count==1 and post.call_args.args[0].endswith('/Items/'+'1'*32+'/Refresh')
    assert post.call_args.kwargs['params']['replaceAllMetadata']=='false'
    assert not jelly.status()['pending']
    for folders in ([video,other], [music,music], [dict(music,ItemId='invalid')]):
        get.return_value.json.return_value=folders
        assert 'attente' in jelly.request_music_scan()
        assert jelly.status()['pending']==1 and post.call_count==1
    get.return_value.json.return_value=[music]
    post.return_value.status_code=403
    jelly.retry()
    assert jelly.status()['pending']==1 and '403' in jelly.status()['last']
    post.return_value.status_code=503
    jelly.notify([m.LIBRARY/'old'/'one.opus'],'Deleted')
    assert 'attente' in jelly.request_music_scan() and jelly.status()['pending']==2
    post.reset_mock()
    post.return_value.status_code=204
    jelly.retry()
    assert post.call_count==2 and post.call_args_list[0].args[0].endswith('/Media/Updated')
    assert post.call_args.args[0].endswith('/Items/'+'1'*32+'/Refresh')
    assert jelly.status()['pending']==0
    jelly.retry()
    assert post.call_count==2
print('Analyse musicale ciblée, bibliothèques ambiguës et reprise OK')
