"""Synthetic Opus only. Exercise the actual maintenance routes and rsgain."""
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from mutagen.ogg import OggPage
from mutagen.oggopus import OggOpus
import session_fixture
import server
import gain_audit as audit
from gain_audit import catalog, lib, m

client = server.app.test_client()
url = '/maintenance/gain'
headers = {'Authorization':'Basic YWRtaW46', 'X-SupraBox':server.token}


def post(body):
    return client.post(url, json=body, headers=headers).status_code


def report():
    for _ in range(500):
        status = client.get(url, headers=headers).get_json()
        if not status['running']:
            assert not lib.operations.locked()
            return status['report']
        time.sleep(.02)
    raise AssertionError('timeout')


with tempfile.TemporaryDirectory() as work:
    m.STATE = Path(work)
    m.LIBRARY = m.STATE/'library'
    m.LIBRARY.mkdir()
    files = []
    for i in (1, 2):
        path = m.LIBRARY/f'{i}.opus'
        m.run(['ffmpeg','-v','error','-f','lavfi','-i',f'sine=f={440*i}:d=3',path])
        audio = OggOpus(path)
        audio['replaygain_track_gain'] = '3.50 dB' if i == 1 else '20 dB'
        audio['r128_track_gain'] = '-384' if i == 1 else '0'
        audio['replaygain_album_gain'] = '1.00 dB'
        if i == 2:
            audio['r128_album_gain'] = '32768'
            audio['replaygain_track_peak'] = ['NaN','0.5']
        audio.save()
        if i == 1:
            with path.open('r+b') as out:
                page = OggPage(out)
                head = page.packets[0]
                page.packets[0] = head[:16]+bytes([0,5])+head[18:]
                out.seek(0)
                out.write(page.write())
        files.append(dict(root='library', codec='Opus', rel=path.name, stamp=catalog.stamp(path),
                          n=i, total=2, disc=1, discs=1))
    original = [m.digest(p) for p in sorted(m.LIBRARY.iterdir())]
    lib.data = dict(time=1)
    lib.albums = {'x':dict(artist='Test', album='Opus', files=files)}
    assert post({'deep':'yes'}) == 400
    assert post({'deep':True,'apply':True}) == 400
    with lib.operations:
        assert post({'deep':False}) == 409
    assert post({'deep':False}) == 202
    a,b = report()['items'][0]['rows']
    assert a['track']['delta'] == 0 and a['header'] == 5 and 'rgPeak' not in a['track']
    assert b['track']['delta'] == 15 and len(b['invalid']) == 2
    assert post({'deep':True}) == 202
    result = report()
    assert result['verified'] == 2, result
    album = result['items'][0]
    assert album['id'] == 'x'
    a,b = album['rows']
    assert 4 < a['track']['rgOffset'] < 6 and a['proposed']['header'] == 0
    assert b['track']['rgPeak'] > 0 and 'Risque de saturation' in album['notes']
    assert a['sha256'] == audit.batch_audio.stream(m.LIBRARY/'1.opus')[0]
    assert 'rgOffset' not in a['album'] and result['albumLow'] is None
    assert -23 < album['measured']['level'] < -20
    with patch.object(audit,'measure',side_effect=InterruptedError):
        assert post({'deep':True}) == 202
        assert report() == result
    real = audit.batch_audio.stream
    with patch.object(audit.batch_audio,'stream',side_effect=lambda p:real(p) if p.parent == m.LIBRARY else ('changed',0,0)):
        assert post({'deep':True}) == 202
        assert report()['verified'] == 0
    # Compensating tag and header gains produce a single album level.
    path = m.LIBRARY/'1.opus'
    audio = OggOpus(path)
    audio['replaygain_album_gain'] = '-4.00 dB'
    audio.save()
    files[0]['stamp'] = catalog.stamp(path)
    original[0] = m.digest(path)
    assert post({'deep':True}) == 202
    compensated = report()
    assert compensated['albumLow'] == compensated['albumHigh'] is not None
    assert 'ReplayGain album variable' not in compensated['items'][0]['notes']
    files[0]['total'] = 3
    assert post({'deep':True}) == 202
    assert report()['verified'] == 0
    files[0]['stamp'] = []
    assert post({'deep':True}) == 202
    assert report()['items'][0]['rows'][0]['error']
    assert original == [m.digest(p) for p in sorted(m.LIBRARY.iterdir())]
    assert sorted(p.name for p in m.STATE.iterdir()) == ['gain-audit.db','library']
    print('ReplayGain audit OK')
