"""Synthetic fixtures only. No disk or server measurements."""
import unittest
from ssd_protocol import CASES,report


def fixture(prefix):
    return [dict(id=prefix+str(i),status='done',protocol=1,total=4,models=['demo'],
                 results=[dict(model='demo',case=c['case'],loadedBefore=j!=0,digest='fake',
                               valid=True,success=True,elapsedMs=i+2,loadMs=0)
                          for j,c in enumerate(CASES)]) for i in range(3)]


class Protocol(unittest.TestCase):
    def test_baseline(self):
        ref = report(fixture('x'))
        self.assertNotIn('after',ref)
        row = ref['before']['results'][0]
        self.assertFalse(row['loadedBefore'])
        self.assertEqual(row['medians']['elapsedMs'],3)
        self.assertIsNone(row['medians']['promptMs'])

    def test_incompatible(self):
        for key,value in [('digest',None),('digest','changed'),('loadedBefore',None),
                          ('loadedBefore',True),('case','other')]:
            data = fixture('x')
            data[1]['results'][0][key]=value
            with self.assertRaises(ValueError):
                report(data)
        with self.assertRaises(ValueError):
            report(fixture('x'),fixture('x'))

    def test_inexact(self):
        trial = fixture('y')
        trial[0]['results'][0]['success']=False
        changes = report(fixture('x'),trial)['changes']
        self.assertIsNone(changes[0]['delta']['loadMs'])
        self.assertEqual(changes[1]['delta']['loadMs'],0)


if __name__=='__main__':
    unittest.main()
