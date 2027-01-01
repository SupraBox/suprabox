"""Run under Linux with --network none. No service or persistent data."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock
import uuid

import audio_tasks as tasks
import audio_worker as worker


class Worker(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.track = self.root / 'input.flac'
        subprocess.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=duration=2',self.track], check=True)

    def publish(self, operation='probe', options=None, source='input.flac'):
        folder = self.root / uuid.uuid4().hex
        folder.mkdir()
        (folder/'input.flac').write_bytes(self.track.read_bytes())
        tmp = folder/'req.tmp'
        tmp.write_text(json.dumps(dict(operation=operation,options={} if options is None else options,source=source)))
        tmp.rename(folder/'request.json')
        return folder

    def result(self, folder):
        self.assertEqual(worker.run_once(self.root),1)
        data = json.loads((folder/'result.json').read_text())
        self.assertTrue(data['ok'],data)
        return data['result']

    def test_audio(self):
        folder = self.publish()
        self.assertEqual(self.result(folder),dict(codec='flac',duration=2,rateHz=44100,channels=1))
        self.assertEqual(worker.run_once(self.root),0)
        (folder/'result.json').unlink()
        self.assertEqual(worker.run_once(self.root),0)
        for fmt in ('opus','mp3'):
            job = self.publish('encode',dict(format=fmt))
            result = self.result(job)
            encoded = job/'out'/result['file']
            self.assertEqual(encoded.stat().st_size,result['bytes'])
            again = self.publish('gain',source='input.'+fmt)
            (again/('input.'+fmt)).write_bytes(encoded.read_bytes())
            gain = self.result(again)
            tagged = again/'out'/gain['file']
            self.assertEqual((again/('input.'+fmt)).read_bytes(),encoded.read_bytes())
            deep = self.publish(options=dict(deep=True,flac=False),source='input.'+fmt)
            (deep/('input.'+fmt)).write_bytes(tagged.read_bytes())
            self.assertEqual(self.result(deep),{'integrity':'ok'})
            from mutagen import File
            self.assertTrue(any('replaygain_track_gain' in k.lower() for k in File(tagged)), (fmt, list(File(tagged))))
            subprocess.run(['ffmpeg','-v','error','-xerror','-i',tagged,'-f','null','-'],check=True)

    def test_deep(self):
        for flac in (True,False):
            job = self.publish(options=dict(deep=True,flac=flac))
            self.assertEqual(self.result(job),{'integrity':'ok'})
            self.assertFalse(list((job/'out').iterdir()))
            bad = self.publish(options=dict(deep=True,flac=flac))
            (bad/'input.flac').write_bytes(b'fLaCbroken')
            self.assertEqual(self.result(bad),{'integrity':'invalid'})
        with patch.object(tasks,'_run',side_effect=FileNotFoundError), self.assertRaises(FileNotFoundError):
            tasks._integrity(0,'.flac',dict(deep=True,flac=True))

    def test_bad_jobs(self):
        jobs = [self.publish(source=name) for name in ('../signal.flac','/etc/passwd','x\\y','request.json')]
        jobs += [self.publish('unknown'),self.publish('encode',dict(kbps=True)),
                 self.publish('encode',dict(format='-i')),self.publish('probe',dict(url='file:xyz'))]
        for name in ('request.json','input.flac','out'):
            job = self.publish()
            (job/name).unlink(missing_ok=True)
            (job/name).symlink_to(self.track if name!='out' else self.root)
            jobs.append(job)
        job = self.publish()
        os.link(job/'input.flac',job/'link')
        jobs.append(job)
        job = self.publish()
        (job/'request.json').write_bytes(b' '*(worker.REQUEST_LIMIT+1))
        jobs.append(job)
        job = self.publish()
        (job/'request.json').write_text('{"operation":"extract","operation":"probe","options":{},"source":"input.flac"}')
        jobs.append(job)
        (self.root/uuid.uuid4().hex).symlink_to(self.root)
        self.assertEqual(worker.run_once(self.root),len(jobs))
        for job in jobs:
            self.assertEqual(json.loads((job/'result.json').read_text()),worker.FAIL,job)
        self.assertEqual(worker.run_once(self.root),0)

    def test_limits(self):
        with patch.object(worker.socket,'if_nameindex',return_value=[(1,'eth0')]), patch.object(Path,'read_text',return_value='0x1'), self.assertRaises(ValueError):
            worker.run_once(self.root)
        job = self.publish()
        with patch.object(worker,'TIMEOUT',0):
            self.assertEqual(worker.run_once(self.root),1)
        self.assertEqual(json.loads((job/'result.json').read_text()),worker.FAIL)

    def test_extract_contract(self):
        self.track = self.track.rename(self.root/'input.zip')
        module = Mock()
        out = self.root / 'out'
        out.mkdir()
        module.extract.return_value = {'files':[]}
        with patch.dict('sys.modules', import_tasks=module):
            self.assertEqual(tasks.execute('extract',self.track,out,{}),{'files':[]})
            module.extract.assert_called_once_with(self.track,out,{})
            def extract(*args):
                (out/'track.flac').write_bytes(b'signal')
                return {'files':['track.flac']}
            module.extract.side_effect = extract
            self.assertEqual(tasks.execute('extract',self.track,out,{}),{'files':['track.flac']})
            (out/'track.flac').unlink()
            with patch.object(tasks,'MAX_OUTPUT',1), self.assertRaises(ValueError):
                tasks.execute('extract',self.track,out,{})
            (out/'track.flac').unlink()
            def bad(*args):
                (out/'bad').symlink_to(self.track)
                return {"files":["bad"]}
            module.extract.side_effect = bad
            with self.assertRaises(ValueError):
                tasks.execute('extract',self.track,out,{})


if __name__ == '__main__':
    unittest.main(verbosity=2)
