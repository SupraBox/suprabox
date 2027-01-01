"""Optional Pi renderer tests, with synthetic metadata and no audio or network."""
import io
import json
import os
import threading
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

os.environ['SDL_VIDEODRIVER']='dummy'
try:
    import native_display as d
except ModuleNotFoundError as e:
    if e.name!='pygame':
        raise
    d = None


def item(**kw):
    raw = dict(active=True,playing=True,positionMs=19500,durationMs=176000,
               track=dict(title='Au bord du jour', artist='Noé', album='Horizons'),
               next=dict(title='Sans détour'), quality=dict(codec='FLAC',bits=24,rate=44100,channels=2),
               waveform=[40, 100, 230, 160] * 38,
               lyrics=[dict(ms=20000,text='Seconde ligne'),dict(ms=1000,text='Première ligne')])
    raw.update(kw)
    return json.dumps(raw).encode()


@unittest.skipIf(d is None, 'Requires python3-pygame on display host')
class Display(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d.pg.display.init()
        d.pg.font.init()

    @classmethod
    def tearDownClass(cls):
        d.font.cache_clear()
        d.pg.quit()

    def test_rgb24_background_covers_entire_surface(self):
        view = d.View(d.pg.Surface(d.SIZE), 0)
        rgb = d.pg.Surface((64,64), depth=24)
        rgb.fill((180,140,110))
        with patch.object(d,'decode',return_value=rgb):
            view.artwork(b'cover')
        colors = [view.background.get_at((x,100))[:3] for x in range(d.SIZE[0])]
        self.assertGreater(min(min(c) for c in colors), 25)
        for channel in zip(*colors):
            self.assertLessEqual(max(channel)-min(channel), 3)

    def setUp(self):
        self.screen = d.pg.Surface(d.SIZE)
        self.view = d.View(self.screen,0)

    def test_wrapped_lyric(self):
        message='Une lumière au loin traverse la mer et rejoint le port au lever du jour'
        with patch.object(self.view,'label') as label:
            self.view.active_lyric(message,568,640)
            self.assertEqual(label.call_count,2)
            self.assertEqual(' '.join(c.args[0] for c in label.call_args_list),message)
            for call in label.call_args_list:
                self.assertLessEqual(call.args[2]+d.font(29,True).get_height(),425)

    def test_formats_and_lyrics(self):
        data = d.parse(item())
        self.assertIn(('FRÉQUENCE','44,1 kHz'),d.quality(data['quality']))
        self.assertEqual(data['times'],[1000,20000])
        self.assertEqual(d.position(data,1),20500)
        self.assertEqual(d.position(data,999),176000)
        self.assertIsNone(d.parse(b'{"active": false}'))
        self.assertIsNone(d.parse(b'{"active": true, "track": "bad"}'))

    def test_controller_palette(self):
        for color in ('orange','red','blue','violet','green'):
            data=d.parse(item(tvAccent=color,playing=False))
            self.assertTrue(self.view.frame((data,None,0),0))
            self.assertEqual(self.screen.get_at((1160,67))[:3],d.ACCENTS[color])
        self.assertEqual(d.parse(item(tvAccent=[]))['accent'],d.LIME)
        self.assertEqual(d.parse(item())['accent'],d.LIME)

    def test_modes(self):
        snapshot=(d.parse(item()),None,0)
        screens=set()
        for i in range(3):
            self.view.mode=i
            self.assertTrue(self.view.frame(snapshot,0))
            screens.add(d.pg.image.tostring(self.screen,'RGB'))
            self.assertFalse(self.view.frame(snapshot,.1))
        self.assertEqual(len(screens),3)
        self.assertTrue(self.view.frame(snapshot,.5))
        self.assertIsNone(d.pg.mixer.get_init())

    def test_unavailable_pause_and_stale(self):
        data=d.parse(item(playing=False, lyrics=[], waveform=[], quality=None))
        self.assertTrue(self.view.frame((data,None,0),0))
        self.assertFalse(self.view.frame((data,None,12),12))
        self.assertTrue(self.view.frame((data,None,60),60))
        self.assertEqual(self.view.last[0],'idle')
        self.assertTrue(self.view.frame((d.parse(item()),None,61),61))
        self.view.frame((data,None,61),74)
        self.assertEqual(self.view.last[0],'idle')

    def test_energy(self):
        energy=d.Energy()
        paused=d.parse(item(playing=False,tvPower=dict(idle=1,eco=2,cec=True)))
        playing=d.parse(item(output='HDMI',tvPower=dict(idle=1,eco=2,cec=True)))
        with patch.object(d.threading,'Thread') as thread:
            self.assertEqual(energy.update(playing,0),'awake')
            self.assertEqual(energy.update(paused,60),'black')
            self.assertEqual(energy.update(paused,120),'eco')
            thread.assert_not_called()
            self.assertEqual(energy.update(playing,125),'awake')
            energy.update(playing,128)
            energy.update(None,131)
            energy.update(playing,134)
            energy.update(paused,140)
            energy.update(d.parse(item(output='HDMI')),143)
            thread.assert_not_called()

    def test_reconnect(self):
        stop=threading.Event()
        inbox=[None]
        with patch.object(d,'fetch',side_effect=[ConnectionRefusedError(),item(),ValueError()]) as get, \
                patch.object(stop,'wait') as wait:
            wait.side_effect=lambda n: stop.set() if wait.call_count==2 else None
            d.poll(stop,inbox)
        self.assertEqual(get.call_count,3)
        self.assertIsNone(inbox[0][1])
        self.assertEqual(inbox[0][0]['artist'],'Noé')

    def test_handoff(self):
        stop=threading.Event()
        inbox=[None]
        seen=[]
        def wait(seconds):
            seen.append((inbox[0][0],seconds))
            if len(seen)==4:
                stop.set()
        meta=dict(tvRevision='R',tvView='paroles')
        responses=[item(**meta),b'old',item(active=False,**meta),
                   item(track=dict(title='Suite',album='Autre'),**meta),b'new',ValueError()]
        with patch.object(d,'fetch',side_effect=responses),patch.object(stop,'wait',side_effect=wait):
            d.poll(stop,inbox)
        self.assertIs(seen[0][0],seen[1][0])
        self.assertEqual(seen[1][1],.4)
        self.assertEqual(seen[2][0]['title'],'Suite')
        self.assertIsNone(seen[3][0])

    def test_cover(self):
        self.assertIsNone(d.decode(b'not a jpeg'))
        self.assertIsNone(d.decode(bytes.fromhex('ffd8 ffc0 0011 08 ffff ffff')))
        art=d.pg.Surface((64,64))
        art.fill((80,170,155))
        buf=io.BytesIO()
        d.pg.image.save(art,buf,'cover.jpg')
        self.view.frame((d.parse(item()),buf.getvalue(),0),1)
        self.assertEqual(self.view.art.get_size(),(424,424))

    def test_jukebox(self):
        def show(t, title, album, image, playing=True):
            raw=item(track=dict(title=title,artist='Démo',album=album),playing=playing,positionMs=0)
            self.view.frame((d.parse(raw),image,t),t)
        old,new=d.pg.Surface((64,64)),d.pg.Surface((64,64))
        old.fill((182,55,50))
        new.fill((30,80,178))
        with patch.object(d,'decode',side_effect=lambda b:old if b==b'old' else new if b else None):
            show(0,'A','Un',b'old')
            show(.5,'B','Un',b'old')
            self.assertIsNone(self.view.outgoing)
            self.assertAlmostEqual(self.view.spin_time,.5)
            with patch.object(d.pg.draw,'arc') as arcs:
                self.view.record(1)
                self.assertAlmostEqual(arcs.call_args_list[0].args[3],-d.math.pi/4)
            previous=self.view.small.get_at((153,163))
            show(1,'C','Deux',b'new')
            self.assertEqual(self.screen.get_at((225,350)),previous)
            self.assertNotEqual(previous,self.view.small.get_at((153,163)))
            for t in (1.2,1.4,1.56,1.725,1.8,1.95,2.1,2.3):
                show(t,'C','Deux',b'new')
                self.assertIsNotNone(self.view.outgoing)
            show(2.51,'C','Deux',b'new')
            self.assertIsNone(self.view.outgoing)
            self.assertEqual(self.screen.get_at((225,350)),self.view.small.get_at((153,163)))
            spin=self.view.spin_time
            show(3,'C','Deux',b'new',False)
            self.assertEqual(spin,self.view.spin_time)
            show(4,'D','Trois',b'old')
            show(4.2,'E','Quatre',b'new')
            self.view.mode=1
            show(4.3,'E','Quatre',b'new')
            self.assertIsNotNone(self.view.outgoing)
            for mode in (1,2):
                self.view.mode=mode
                start=6*mode
                show(start,'F','Cinq',b'old')
                self.assertIsNotNone(self.view.outgoing)
                show(start+2,'G','Cinq',b'old')
                self.assertIsNone(self.view.outgoing)
                spin=self.view.spin_time
                show(start+2.5,'G','Cinq',b'old')
                self.assertNotEqual(spin,self.view.spin_time)
                show(start+3,'E','Quatre',b'new')
                self.assertIsNotNone(self.view.outgoing)
            show(16,'F','Cinq',None)
            self.assertIsNone(self.view.art)

    def test_remote_revision_and_idle(self):
        def frame(t, view, revision, active=True):
            raw = item(tvRevision=revision, tvView=view, active=active, playing=False)
            self.view.frame((d.parse(raw),None,t),t)
        frame(1,'paroles','A',False)
        self.assertEqual(self.view.last[0],'idle')
        self.assertEqual(self.view.mode,2)
        frame(2,'paroles','A')
        self.view.mode=0
        frame(3,'paroles','A')
        self.assertEqual(self.view.mode,0)
        frame(4,'unknown','B')
        self.assertEqual(self.view.mode,0)
        frame(5,'audiophile','B')
        self.assertEqual(self.view.mode,1)
        frame(70,'audiophile','B')
        self.assertEqual(self.view.last[0],'idle')
        frame(71,'paroles','C')
        self.assertEqual(self.view.mode,2)
        self.assertNotEqual(self.view.last[0],'idle')

    def test_backend(self):
        with patch.object(d.sys,'platform','linux'), patch.dict(os.environ,{},clear=True):
            self.assertEqual(d.backend('auto'),'kmsdrm')
            for name in ('DISPLAY','WAYLAND_DISPLAY'):
                with patch.dict(os.environ,{name:'test'}):
                    self.assertEqual(d.backend('auto'),'desktop')
                    self.assertEqual(d.backend('kmsdrm'),'kmsdrm')

    def test_preflight(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(d,'video_drivers',return_value={'x11'}) as drivers, \
                patch.object(d,'hdmi_status',return_value=''), patch('builtins.print') as report:
            dev=Path(tmp)
            with self.assertRaisesRegex(ValueError,'KMSDRM'):
                d.diagnose('kmsdrm',dev)
            drivers.return_value={'kmsdrm'}
            with self.assertRaises(d.MissingCard):
                d.diagnose('kmsdrm',dev)
            (dev/'dri').mkdir()
            (dev/'dri/card1').touch()
            d.diagnose('kmsdrm',dev)
            self.assertGreaterEqual(report.call_count,2)
            with patch.object(d.os,'access',return_value=False), self.assertRaisesRegex(ValueError,'DRM'):
                d.diagnose('kmsdrm',dev)

    def test_sysfs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            self.assertIsNone(d.hdmi_status(root))
            status=root/'card1-HDMI-A-1/status'
            status.parent.mkdir()
            status.write_text('disconnected\n')
            self.assertEqual(d.hdmi_status(root),'')
            status.write_text('connected\n')
            self.assertEqual(d.hdmi_status(root),'1')

    def test_kms_retry_and_reconnect(self):
        stop=threading.Event()
        quit_event=d.pg.event.Event(d.pg.QUIT)
        empty=d.pg.event.Event(d.pg.NOEVENT)
        with patch.object(d,'hdmi_status',side_effect=['1','1','','1']), \
                patch.object(d,'open_screen',side_effect=[d.pg.error('HDMI'),self.screen,self.screen]) as opened, \
                patch.object(d.pg.display,'quit'), patch.object(d.pg.display,'flip'), \
                patch.object(d.pg.event,'wait',side_effect=[empty,quit_event]), \
                patch.object(d.time,'monotonic',side_effect=range(5,100,5)), \
                patch.object(stop,'wait') as wait, patch('builtins.print'):
            d.run('kmsdrm',0,stop,[(None,None,0)])
            self.assertEqual(opened.call_count,3)
            self.assertEqual([call.args[0] for call in wait.call_args_list],[5,3])

    def test_no_redirect(self):
        with patch.object(d.http.client,'HTTPConnection') as conn:
            conn.return_value.getresponse.return_value.status=302
            self.assertRaises(ValueError,d.fetch,'/cover')
            conn.assert_called_once_with('127.0.0.1',8792,timeout=7)
            conn.return_value.close.assert_called_once()


if __name__=='__main__':
    unittest.main()
