"""Synthetic index snapshots only. No library scan or media reads."""
from copy import deepcopy
from datetime import date
import unittest
from unittest.mock import patch

from playlist_dates import filter_tracks, year


class Dates(unittest.TestCase):
    def test_tempo(self):
        rows=[dict(bpm=v) for v in (110,124.5,140,109,141,None,True,'120')]
        self.assertEqual(filter_tracks(rows,dict(bpmMin=110,bpmMax=140)),rows[:3])
        self.assertEqual(filter_tracks(rows,{}),rows)
        for query in (dict(bpmMin=130,bpmMax=100),dict(bpmMin=True),dict(bpmMax=0)):
            with self.assertRaises(ValueError):
                filter_tracks(rows,query)

    def test_priority_and_legacy(self):
        for value in (1992, ' 1992 ', '1992-02', '1992-02-29'):
            self.assertEqual(year(dict(originalYear=value,releaseYear=2019)),1992)
        self.assertEqual(year(dict(year='1998-06-05')),1998)
        self.assertEqual(year(dict(originalYear=None,releaseYear=' 2018 ')),2018)
        self.assertIsNone(year({}))

    def test_abnormal(self):
        for value in (True, 1991.0, {}, [], '1991?', '1991-13', '1991-02-29',
                      '1991-01-00', '0000', 1234, date.today().year+1, 9999):
            with self.subTest(value=value):
                self.assertIsNone(year(dict(releaseYear=value)))
                self.assertEqual(year(dict(originalYear=value,releaseYear=1997)),1997)

    def test_bounds_and_energy(self):
        rows=[dict(originalYear='1990',releaseYear=2018,energy=60),
              dict(releaseYear='1999-12',energy=99.5),
              dict(originalYear=1989,releaseYear=1992,energy=65),
              dict(originalYear=1991,energy=59),dict(energy=100),
              dict(originalYear=1992,energy=True),dict(energy=float('nan'))]
        before=deepcopy(rows)
        self.assertEqual(filter_tracks(rows,dict(yearMin=1990,yearMax=1999,energyMin=60)),rows[:2])
        self.assertEqual(filter_tracks(rows,dict(yearMax=1989)),rows[2:3])
        self.assertEqual(filter_tracks(rows,dict(yearMin=1999)),rows[1:2])
        self.assertEqual(filter_tracks(rows,dict(energyMin=0)),rows[:5])
        self.assertEqual(filter_tracks(rows,{}),before)
        self.assertEqual(rows,before)
        for plan in (dict(yearMin=2000,yearMax=1999),dict(yearMin='1990'),
                     dict(yearMax=False),dict(count=0),dict(energyMin=101)):
            with self.assertRaises(ValueError):
                filter_tracks(rows,plan)

    def test_index_and_copies(self):
        import playlist_catalog as pc
        opus=dict(id='o',stamp=[1],disc=1,n=1,artist='A',title='B',seconds=120,
                  root='library',codec='Opus',rel='B.opus',recording='r',release='s',year='2016-01')
        flac=dict(opus,id='f',root='archive',codec='FLAC',rel='B.flac',originalYear='1994',year='2007')
        files={'o':opus,'f':flac}
        before=deepcopy(files)
        albums={'a':dict(files=list(files.values()))}
        with patch.object(pc.lib,'albums',albums), patch.object(pc.lib,'data',dict(files=files)), \
             patch.object(pc.catalog,'checked',side_effect=lambda f:f['rel']), \
             patch.object(pc.os,'access',return_value=True) as readable, \
             patch.object(pc.catalog,'read',side_effect=AssertionError('Relecture')):
            track,=pc.tracks(['o'])
            self.assertIsNone(track['originalYear'])
            self.assertEqual(year(track),2016)
            self.assertEqual(pc.tracks([]),[])
            readable.side_effect=lambda path,mode:path.endswith('.opus')
            self.assertEqual(year(pc.tracks()[0]),2016)
            readable.side_effect=None
            track,=pc.tracks()
            self.assertEqual((track['fileId'],year(track),track['releaseYear']),('o',1994,2016))
            with patch.dict(opus,originalYear='9999',year=None):
                track,=pc.tracks()
                self.assertEqual((track['originalYear'],track['releaseYear']),(1994,2007))
                with patch.dict(flac,release='different'):
                    self.assertIsNone(pc.tracks()[0]['releaseYear'])
                with patch.dict(flac,release=''), patch.dict(opus,release=''):
                    self.assertIsNone(pc.tracks()[0]['releaseYear'])
            with patch.dict(flac,recording='different'):
                self.assertEqual({t['fileId']:year(t) for t in pc.tracks()},{'o':2016,'f':1994})
            with patch.dict(opus,originalYear='1993'):
                self.assertEqual(year(pc.tracks()[0]),1993)
            self.assertEqual(files,before)


if __name__=='__main__':
    unittest.main()
