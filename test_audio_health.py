"""Read-only audio inspection against temporary synthetic files."""
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC, Picture
from PIL import Image

import catalog
import worker_client
import json
import os
import pipeline as m
from audio_health import inspect_file


def queued(path, record):
    root = path.parent.resolve()/'jobs'
    root.mkdir(exist_ok=True)
    original_wait = worker_client._wait
    flac = record['codec'] == 'FLAC'
    def respond(fd, deadline):
        job, = root.iterdir()
        request = json.loads((job/'request.json').read_text())
        assert request == dict(operation='probe', source='input'+path.suffix,
                               options=dict(deep=True, flac=flac))
        assert not (job/'out').exists()
        assert (job/request['source']).read_bytes() == path.read_bytes()
        (job/'out').mkdir()
        (job/'tmp').write_text(json.dumps(response))
        (job/'tmp').replace(job/'result.json')
        return original_wait(fd, deadline)
    with patch.dict(os.environ, SUPRABOX_JOBS_DIR=str(root)), patch.object(worker_client,'_wait',respond), \
            patch('audio_health.subprocess.run') as local, patch('audio_health._suspicion',return_value=(None,'')) as spectral:
        for value in ('ok','invalid'):
            response = dict(ok=True,result=dict(integrity=value))
            result = inspect_file(record, True)
            assert any('intégrité' in i or 'décodage' in i for i in result['issues']) == (value == 'invalid')
        for response in [dict(ok=True,result={}),dict(ok=False,error='down')]:
            try:
                inspect_file(record, True)
            except worker_client.WorkerError:
                pass
            else:
                raise AssertionError('Worker unavailable')
        assert spectral.call_count == int(flac)
        local.assert_not_called()
        assert not list(root.iterdir())


def test():
    with TemporaryDirectory() as tmp, patch.object(m, 'ARCHIVE', Path(tmp)):
        p = Path(tmp) / 'sound.flac'

        def row():
            return catalog.read(p, 'archive', p.name, catalog.stamp(p))

        m.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
               'sine=frequency=440:duration=4', p])
        f = row()
        queued(p, f)
        report = inspect_file(f, True)
        assert report['suspicion'] is None and report['cover'] == 'Absente', report
        assert any('Tags manquants' in x for x in report['issues'])
        tags = FLAC(p)
        tags.update(dict(album='Test', artist='Test', title='A', tracknumber='3/2'))
        image = Picture()
        buf = BytesIO()
        Image.new('RGB', (250, 250)).save(buf, 'JPEG')
        image.data = buf.getvalue()
        image.type = 3
        tags.add_picture(image)
        tags.save()
        assert 'modifié' in inspect_file(f)['issues'][0]
        report = inspect_file(row())
        assert '250 × 250' in report['cover'] and len(report['issues']) == 2, report
        p.write_bytes(p.read_bytes()[:-1000])
        assert any('intégrité' in x for x in inspect_file(row(), True)['issues'])
        p.unlink()
        for rate in (32000, 48000):
            m.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                   f'anoisesrc=amplitude=0.1:seed=42:duration=4:r={rate}', '-af', 'aresample=48000:filter_size=256', p])
            report = inspect_file(row(), True)
            assert report['suspicion'] is not None, report
            assert (report['suspicion'] >= 50) == (rate == 32000), report
            p.unlink()
        p = Path(tmp) / 'sound.opus'
        m.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
               'sine=frequency=440:duration=2', '-metadata', 'title=Test',
               '-metadata', 'artist=Test', '-metadata', 'album=Test',
               '-metadata', 'track=1', p])
        Image.new('RGB', (800, 800)).save(p.parent / 'cover.jpg')
        f = row()
        queued(p, f)
        report = inspect_file(f, True)
        assert not report['issues'] and report['cover'].startswith('Externe'), report
        p.write_bytes(b'broken')
        f['stamp'] = catalog.stamp(p)
        assert 'Erreur de décodage audio' in inspect_file(f, True)['issues']
        print('Santé audio · tags, images, intégrité, spectre OK')


if __name__ == '__main__':
    test()
