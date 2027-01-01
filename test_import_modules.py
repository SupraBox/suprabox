"""Opt-out at the import boundaries. Only temporary files and synthetic audio."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import uuid
import zipfile
import yaml

import catalog
import community
import corrections
import editions
import external_links
import lidarr
import maintenance
import module_policy
import pipeline as m


class ImportModules(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        for key in ('INBOX','STATE','ARCHIVE','LIBRARY','EXPORT'):
            folder=self.root/key
            folder.mkdir()
            change=patch.object(m,key,folder)
            change.start()
            self.addCleanup(change.stop)
        local=patch.dict(community.cache,clear=True)
        local.start()
        self.addCleanup(local.stop)
        community.init()
        for name in ('musicbrainz','acoustid','lidarr'):
            module_policy.set_enabled(name,False)

    def test_musicbrainz(self):
        with patch.object(community,'remote') as remote,patch.object(m,'run') as run:
            for fn in (lambda:editions.remote('/demo'),lambda:corrections.lookup('demo'),
                       lambda:m.beet_import(None,None,None,None),
                       lambda:maintenance.stage({},'retag','',None),
                       lambda:maintenance.stage({},'retag-both','',None),
                       lambda:maintenance.stage_opus_tags({},'',None)):
                with self.assertRaisesRegex(ValueError,'MusicBrainz désactivé'):
                    fn()
            self.assertEqual(external_links.lookup('release','demo','album',True),({},'offline'))
            remote.assert_not_called()
            run.assert_not_called()
            module_policy.set_enabled('musicbrainz',True)
            editions.remote('/demo')
            remote.assert_called_once()

    def test_retag_does_not_fetch_art(self):
        module_policy.set_enabled('musicbrainz',True)
        out=self.root/'out'
        out.mkdir()
        (m.INBOX/'1.flac').touch()
        choice=str(uuid.uuid4())
        messages=[]
        def config():
            return yaml.safe_load((self.root/'config.yaml').read_text())
        def simulate(args):
            import time
            self.assertNotIn('fetchart',config()['plugins'])
            self.assertNotIn('fetchart',config())
            self.assertIn(choice,args)
            (self.root/'distance.json').write_text('{}')
            (out/'1.flac').touch()
            time.sleep(.6)
        with patch.object(m,'run',simulate),m.retag_lookup(messages.append):
            m.beet_import(m.INBOX,self.root,out,choice)
        self.assertIn('Écriture des copies Beets · 1 / 1',messages)
        with patch.object(m,'run'):
            m.beet_import(m.INBOX,self.root,out,choice)
        self.assertIn('fetchart',config()['plugins'])
        self.assertTrue(config()['fetchart']['auto'])

    def test_chroma_switch(self):
        module_policy.set_enabled('musicbrainz',True)
        out=self.root/'out'
        out.mkdir()
        modes=[]
        def inspect(args):
            cfg=yaml.safe_load((self.root/'config.yaml').read_text())
            modes.append('chroma' in cfg['plugins'].split())
            self.assertEqual(modes[-1],'chroma' in cfg)
        with patch.object(m,'run',inspect):
            for mode in ('fallback','always'):
                with patch.object(m,'MODE',mode):
                    m.beet_import(m.INBOX,self.root,out,None)
                    self.assertEqual(m.MODE,mode)
            self.assertEqual(modes,[False,False])
            module_policy.set_enabled('acoustid',True)
            with patch.object(m,'MODE','fallback'):
                m.beet_import(m.INBOX,self.root,out,None)
                self.assertEqual(modes[-2:],[False,True])
                def turn_off(args):
                    inspect(args)
                    module_policy.set_enabled('acoustid',False)
                with patch.object(m,'run',turn_off),self.assertRaisesRegex(ValueError,'AcoustID désactivé'):
                    m.beet_import(m.INBOX,self.root,out,None)
                self.assertEqual(len(modes),5)

    def test_lidarr(self):
        with patch.object(lidarr.http,'open') as request,patch.object(m,'place') as place,patch.object(m,'TARGET','lidarr'):
            self.assertFalse(m.publication_writable())
            for fn in (lambda:lidarr.api('command',data={}),lambda:lidarr.tracks(1),
                       lambda:m.send_lidarr({},None),lambda:m.publish({},None)):
                with self.assertRaisesRegex(ValueError,'Lidarr désactivé'):
                    fn()
            request.assert_not_called()
            place.assert_not_called()
            module_policy.set_enabled('lidarr',True)
            self.assertTrue(m.publication_writable())

    def test_tagged_zip(self):
        path=m.ARCHIVE/'test.flac'
        m.run(['ffmpeg','-v','error','-f','lavfi','-i','sine=duration=4',path])
        audio=m.FLAC(path)
        audio.update(title='Test',artist='Demo',album='Album',tracknumber='1',tracktotal='1',
                     musicbrainz_albumid=str(uuid.uuid4()),musicbrainz_trackid=str(uuid.uuid4()))
        audio.save()
        src=m.INBOX/'test.zip'
        with zipfile.ZipFile(src,'w') as archive:
            archive.write(path,path.name)
        job=dict(id='test',stamp=m.stamp(src),name=src.name)
        with patch.multiple(m,MODE='always',TARGET='lidarr',AUTO=True,DELETE_ZIP=True), \
             patch.object(m,'_attempt',side_effect=AssertionError),patch.object(community,'remote') as remote:
            track=catalog.read(path,'archive',path.name,catalog.stamp(path))
            result=corrections.compare(dict(artist='Artist',album='Album',files=[track]),True)
            self.assertIn('désactivé',result['notes'][0])
            m.prepare(job,job.update)
            self.assertEqual(job['status'],'review')
            self.assertIn('MusicBrainz désactivé',job['phase'])
            self.assertIn('Lidarr désactivé',job['phase'])
            self.assertEqual(m.stamp(src),job['stamp'])
            self.assertTrue(m.matches(m.STATE/'work'/'test'/'flac',job,'flac'))
            remote.assert_not_called()


if __name__=='__main__':
    unittest.main()
