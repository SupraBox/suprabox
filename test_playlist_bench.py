"""Offline checks for the fixed French model comparison."""
import json
import unittest

from playlist_bench import CASES, check


class PlaylistBench(unittest.TestCase):
    def test_fixtures(self):
        self.assertEqual(len(CASES), 4)
        self.assertEqual(len({c['case'] for c in CASES}), 4)
        expected = {
            'rap-90': ('Rap d’anthologie', 12, 1990, 1999, None),
            'metal': ('Métal et Rock', 15, 2005, None, 80),
            'electro': ('Électro / French Touch', None, None, 2009, None),
            'famille': ('Route en famille', 8, None, None, None),
        }
        for case in CASES:
            with self.subTest(case=case['case']):
                self.assertEqual(set(case), {'case','label','prompt','schema','expected'})
                self.assertRegex(case['case'], r'^[a-z0-9]+(?:-[a-z0-9]+)*$')
                self.assertTrue(case['label'])
                self.assertLess(len(case['prompt']), 800)
                schema = case['schema']
                self.assertEqual(schema, CASES[0]['schema'])
                self.assertFalse(schema['additionalProperties'])
                fields = ['name','count','yearMin','yearMax','energyMin']
                self.assertEqual(schema['required'], fields)
                self.assertEqual(set(schema['properties']), set(fields))
                answer = dict(zip(fields, expected[case['case']]))
                self.assertTrue(check(case, json.loads(json.dumps(answer))))
                self.assertIn(answer['name'], schema['properties']['name']['enum'])
                for field in fields[1:]:
                    rule = schema['properties'][field]
                    self.assertEqual(rule['type'], ['integer','null'])
                    if answer[field] is not None:
                        self.assertTrue(rule['minimum'] <= answer[field] <= rule['maximum'])

    def test_structured_but_wrong(self):
        for case in CASES:
            answer = case['expected']
            self.assertTrue(check(case, dict(reversed(list(answer.items())))))
            for key, value in answer.items():
                wrong = 'Sport' if key=='name' else (None if value is not None else 2000 if key.startswith('year') else 1)
                self.assertFalse(check(case, dict(answer, **{key:wrong})))
                self.assertFalse(check(case, {k:v for k,v in answer.items() if k!=key}))
                if type(value) is int:
                    self.assertFalse(check(case, dict(answer, **{key:float(value)})))
            for bad in [None, [], 'JSON', True, dict(answer,extra=1), dict(answer,count='12')]:
                self.assertFalse(check(case,bad))


if __name__ == '__main__':
    unittest.main()
