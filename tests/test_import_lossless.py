"""Synthetic audio only. Requires FFmpeg, ffprobe, flac, Pillow and Mutagen.

From the repository root: python -B -m unittest discover -s tests -p test_import_lossless.py
"""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from PIL import Image
from mutagen.aiff import AIFF
from mutagen.flac import FLAC
from mutagen.id3 import APIC, TIT2, TRCK, TPOS, TXXX
from mutagen.mp4 import MP4, MP4Cover
from mutagen.wave import WAVE
import import_lossless as m


def ff(*args, raw=None):
    return subprocess.run(['ffmpeg','-nostdin','-v','error','-n',*args],
                          input=raw,check=True,capture_output=True,timeout=30).stdout


def fixture(path, codec, bits=16, channels=1, rate=44100):
    width = bits//8
    # Unequal channels, low bits set, last partial ALAC packet.
    samples = [((i*7919+c*239+1) % (1<<bits)).to_bytes(width,'little')
               for i in range(12007) for c in range(channels)]
    ff('-f',f's{bits}le','-ar',str(rate),'-ac',str(channels),'-i','pipe:0',
       '-c:a',codec,path,raw=b''.join(samples))
    return b''.join(bytes(4-width)+s for s in samples)


def image(color):
    data = BytesIO()
    Image.new('RGB',(27,19),color).save(data,'PNG')
    return data.getvalue()


class Conversion(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.dest = self.root/'out.flac'

    def test_exact(self):
        for ext,codec in [('m4a','alac'),('wav','pcm_s{}le'),('AIFF','pcm_s{}be')]:
            for bits,channels,rate in [(16,1,44100),(24,2,96000)]:
                with self.subTest(ext=ext,bits=bits):
                    path = self.root/f'{bits}.{ext}'
                    expected = fixture(path,codec.format(bits),bits,channels,rate)
                    before = path.read_bytes()
                    inventory = m.inspect_source(path)
                    out = self.root/(path.name+'.flac')
                    report = m.convert(path,out,expected_sha256=inventory['sourceSha256'])
                    self.assertEqual(json.loads(json.dumps(report)),report)
                    self.assertEqual(report['pcmSha256'],hashlib.sha256(expected).hexdigest())
                    self.assertEqual(report['flacSha256'],hashlib.sha256(out.read_bytes()).hexdigest())
                    self.assertEqual(ff('-i',out,'-f','s32le','pipe:1'),expected)
                    info = FLAC(out).info
                    self.assertEqual((info.bits_per_sample,info.channels,info.sample_rate,info.total_samples),
                                     (bits,channels,rate,12007))
                    self.assertEqual(before,path.read_bytes())

    def test_mp4_metadata(self):
        src = self.root/'Titre.M4A'
        fixture(src,'alac',24,2)
        original = MP4(src)
        covers = [image('blue'),image('orange')]
        original.update({'©nam':['Été'],'©ART':['A','B'],'aART':['Ensemble'],
                         'trkn':[(3,9)],'disk':[(2,3)],'©lyr':['Ligne 1\nLigne 2'],
                         '----:com.apple.iTunes:MusicBrainz Album Id':[b'edition'],
                         '----:com.apple.iTunes:Custom':[b'private'],
                         'covr':[MP4Cover(raw,imageformat=MP4Cover.FORMAT_PNG) for raw in covers]})
        original.save()
        before = src.read_bytes()
        report = m.convert(src,self.dest)
        out = FLAC(self.dest)
        self.assertEqual(out['artist'],['A','B'])
        self.assertEqual(out['title'],['Été'])
        self.assertEqual(out['musicbrainz_albumid'],['edition'])
        self.assertEqual(out['lyrics'],['Ligne 1\nLigne 2'])
        self.assertIn('----:com.apple.iTunes:Custom',report['unmapped'])
        self.assertEqual([p.data for p in out.pictures],covers)
        self.assertEqual([p['sha256'] for p in report['images']],[hashlib.sha256(c).hexdigest() for c in covers])
        self.assertEqual(src.read_bytes(),before)

    def test_id3(self):
        for ext,codec,reader in [('aif','pcm_s16be',AIFF),('wav','pcm_s16le',WAVE)]:
            src = self.root/f'Titre.{ext}'
            fixture(src,codec)
            original = reader(src)
            if original.tags is None:
                original.add_tags()
            for frame in [TIT2(encoding=3,text=['Été']),TRCK(text=['3/9']),TPOS(text=['2/3']),
                          TXXX(desc='MusicBrainz Album Id',text=['edition']),
                          APIC(mime='image/png',type=4,desc='Dos',data=image('red'))]:
                original.tags.add(frame)
            original.save()
            before = src.read_bytes()
            out = self.root/(src.name+'.flac')
            m.convert(src,out)
            audio = FLAC(out)
            self.assertEqual([audio[k][0] for k in ('title','tracknumber','tracktotal','discnumber',
                             'disctotal','musicbrainz_albumid')],['Été','3','9','2','3','edition'])
            pic, = audio.pictures
            self.assertEqual((pic.data,pic.type,pic.desc),(image('red'),4,'Dos'))
            self.assertEqual(src.read_bytes(),before)

    def refused(self,src,**kwargs):
        original = src.read_bytes()
        with self.assertRaises(ValueError):
            m.convert(src,self.dest,**kwargs)
        self.assertEqual(src.read_bytes(),original)
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.root.glob('.lossless-*')))

    def test_refusals(self):
        for name,codec,bits,channels in [('aac.m4a','aac',16,1),('float.wav','pcm_f32le',16,1),
                ('wide.wav','pcm_s32le',32,2),('multi.wav','pcm_s16le',16,6),
                ('lossy.mp3','libmp3lame',16,1)]:
            src = self.root/name
            fixture(src,codec,bits,channels)
            self.refused(src)
        single = self.root/'original.m4a'
        fixture(single,'alac')
        dual = self.root/'dual.m4a'
        ff('-i',single,'-map','0:a','-map','0:a','-c','copy',dual)
        self.refused(dual)
        disguised = self.root/'fake.wav'
        disguised.write_bytes(single.read_bytes())
        self.refused(disguised)
        for ext,codec in [('wav','pcm_s16le'),('aiff','pcm_s16be'),('m4a','alac')]:
            src = self.root/('bad.'+ext)
            fixture(src,codec)
            src.write_bytes(src.read_bytes()[:-100])
            self.refused(src)

    def test_source_changed_during_conversion(self):
        src = self.root/'input.wav'
        fixture(src,'pcm_s16le')
        original = src.read_bytes()
        real = m.run
        def change(*args,**kwargs):
            if args[0]=='flac':
                src.write_bytes(original+b'changed')
            return real(*args,**kwargs)
        with patch.object(m,'run',change), self.assertRaisesRegex(ValueError,'Source modifiée'):
            m.convert(src,self.dest)
        self.assertEqual(src.read_bytes(),original+b'changed')
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.root.glob('.lossless-*')))

    def test_bad_image(self):
        src = self.root/'bad-picture.m4a'
        fixture(src,'alac')
        audio = MP4(src)
        audio['covr'] = [MP4Cover(b'invalid',imageformat=MP4Cover.FORMAT_PNG)]
        audio.save()
        self.refused(src)

    def test_changes_and_collisions(self):
        src = self.root/'input.wav'
        fixture(src,'pcm_s24le',24,2)
        self.refused(src,expected_sha256='0'*64)
        link = self.root/'link.wav'
        link.symlink_to(src)
        self.refused(link)
        real = m.run
        def corrupt(*args,**kwargs):
            if args[0]=='ffmpeg' and '-sample_fmt' in args:
                # A valid FLAC of equal duration and depth, with channels swapped.
                args = [*args[:-1],'-af','pan=stereo|c0=c1|c1=c0',args[-1]]
            return real(*args,**kwargs)
        with patch.object(m,'run',corrupt), self.assertRaisesRegex(ValueError,'PCM différents'):
            m.convert(src,self.dest)
        self.assertFalse(self.dest.exists())
        def race(*args,**kwargs):
            if args[0]=='flac':
                self.dest.write_bytes(b'other')
            return real(*args,**kwargs)
        with patch.object(m,'run',race), self.assertRaises(ValueError):
            m.convert(src,self.dest)
        with self.assertRaises(ValueError):
            m.convert(src,self.dest)
        self.assertEqual(self.dest.read_bytes(),b'other')
        self.assertFalse(list(self.root.glob('.lossless-*')))


if __name__=='__main__':
    unittest.main()
