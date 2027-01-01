"""Offline local playback with no archive, external service or encoder at runtime."""
from pathlib import Path
import tempfile
from unittest.mock import patch

from flask import Flask
import accounts
import catalog
import library_ui
import module_policy
import music_radio
import pipeline
import playback


def check():
    app = Flask(__name__)
    app.testing = True
    playback.register(app, lambda: [])
    app.register_blueprint(music_radio.bp)
    client = app.test_client()
    file_id = catalog.key('library/demo.mp3')
    song = pipeline.LIBRARY / 'demo.mp3'
    pipeline.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=duration=2', song])
    original = song.read_bytes()
    item = dict(id=file_id, root='library', rel=song.name, codec='MP3', seconds=2, stamp=catalog.stamp(song))
    row = dict(fileId=file_id, recordingId='demo', artist='Demo', title='Signal',
               playable=True, genres=set(), energy=None, traits=set(), durationMs=2000)
    url = '/listen/stream/' + file_id
    with patch.object(library_ui, 'data', dict(files={file_id:item})), \
         patch.object(module_policy, 'enabled', side_effect=lambda key:key=='playlists'), \
         patch.object(accounts, 'current_user', return_value=dict(id='listener', role='user')), \
         patch('socket.socket.connect', side_effect=AssertionError('network')) as network, \
         patch('subprocess.Popen', side_effect=AssertionError('process')) as process:
        with client.get(url) as response:
            assert response.status_code == 200 and response.mimetype == 'audio/mpeg'
            assert response.data == original
        with client.get(url, headers={'Range':'bytes=30-59'}) as response:
            assert response.status_code == 206 and response.data == original[30:60]
        assert client.get('/listen/signal/'+file_id).json['codec'] == 'MP3'
        with patch.object(music_radio.playlist_profiles,'inventory',return_value=[row]), \
             patch.object(music_radio.listen_history,'signals',return_value={}), \
             patch.object(music_radio,'get_features',None):
            result = client.post('/api/music/radio',json=dict(artist='Demo',count=1))
            assert result.status_code == 200, result.data
            files = result.json['tracks'][0]['files']
            assert [(f['id'],f['codec']) for f in files] == [(file_id,'MP3')]
        assert not pipeline.ARCHIVE.exists()
        song.unlink()
        assert client.get(url).status_code == 409
        network.assert_not_called()
        process.assert_not_called()


if __name__ == '__main__':
    with tempfile.TemporaryDirectory() as root, \
         patch.object(pipeline,'LIBRARY',Path(root)), \
         patch.object(pipeline,'ARCHIVE',Path(root)/'absent'), \
         patch.object(pipeline,'STATE',Path(root)):
        check()
    print('MP3 stream, Range, signal, radio and missing source OK')
