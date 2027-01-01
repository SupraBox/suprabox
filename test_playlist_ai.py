"""Synthetic generator and catalogue only. Run with python3 -B test_playlist_ai.py."""
from copy import deepcopy
import unittest
from unittest.mock import Mock

from playlist_ai import filter_tracks, plan
from playlist_engine import suggestions, preview

OPTIONS = [dict(name='Genre · Jazz', count=24, private='secret'),
           dict(name='Sport', count=80)]
REQUEST = '15 titres de jazz des années 90, énergie minimale 60'
ANSWER = dict(name='Genre · Jazz', title='Swing des années 90',
              description='Un jazz énergique pour garder le rythme.',
              count=15, yearMin=1990, yearMax=1999, energyMin=60)


class LocalPlanner(unittest.TestCase):
    def test_interpret_first(self):
        response=dict(name='Sport',unsupported=False,include=[],exclude=[],artists=[],avoidArtists=[],
                      count=None,energyMin=None,energyMax=None,bpmMin=None,bpmMax=None,
                      yearMin=None,yearMax=None,clean=False)
        model=Mock(return_value=response)
        self.assertEqual(plan('pour le sport', OPTIONS, model, styles=[])['name'],'Sport')
        model.assert_called_once()
        self.assertIn('pour le sport',model.call_args.args[0])
        self.assertNotIn('secret',model.call_args.args[0])
        model.return_value=dict(response,include=['Zouk'])
        styles=[f'Style {i}' for i in range(110)]+['Zouk']
        self.assertEqual(plan('zouk sans limite de titres',OPTIONS,model,styles=styles)['include'],['Zouk'])
        self.assertEqual(len(model.call_args.args[1]['properties']['include']['items']['enum']),106)
        for prompt,changes in [('7 titres pour pédaler',dict(count=20)),
                               ('pour pédaler entre 100 et 125 BPM',dict(bpmMin=80,bpmMax=140)),
                               ('pour pédaler sans rap hardcore',dict(exclude=['Rap'])),
                               ('pour pédaler sans rap hardcore',dict(energyMax=100))]:
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                plan(prompt,OPTIONS,Mock(return_value=dict(response,**changes)),styles=['Rap','Rap hardcore'])
        model.return_value=dict(response,include=['Pop','Variété française'],exclude=['Rap'])
        mix=plan('mixe pop et variété française pas de rap hardcore',OPTIONS,model,
                 styles=['Pop','Variété française','Rap','Rap hardcore'])
        self.assertTrue(mix['fallback'])
        self.assertTrue(mix['name'].endswith('sans Rap hardcore'))

    def test_blend_with_negative_genre(self):
        generate = Mock(side_effect=AssertionError("Model cannot override constraints"))
        prompt = "mixe pop et variété française pas de rap hardcore"
        mix = plan(prompt, OPTIONS, generate)
        self.assertEqual(mix['name'], 'Mix · Pop + Variété française · sans Rap hardcore')
        for request in ('20 titres de pop et variété française sans rap hardcore',
                        'mélange 20 titres pop + chanson française, sauf hardcore rap'):
            parsed = plan(request, OPTIONS, generate)
            self.assertEqual(parsed['name'], mix['name'])
            self.assertEqual(parsed['count'], 20)
        tracks = [dict(fileId=str(i),title='Titre '+str(i),artist='Artiste '+str(i),
                       playable=True,durationMs=180000,genres=genres)
                  for i,genres in enumerate([['pop'],['pop'],['chanson française'],
                    ['Variétés françaises'],['pop','rap hardcore'],['rap','pop'],
                    ['hardcore hip-hop','pop'],['pop','rap'],['jazz'],['pop']])]
        tracks[7]['traits'] = ['aggressive']
        profiles = {'local':dict(available={str(i) for i in range(9)})}
        def select(**kw):
            return preview(mix['name'], profiles, tracks, year=2026, **kw)['tracks']
        rows = select()
        self.assertEqual({t['fileId'] for t in rows},set('012357'))
        self.assertEqual({t['fileId'] for t in rows[1:4:2]},set('23'))
        self.assertEqual(len(select(prior=rows)),6)
        with self.assertRaises(ValueError):
            select(pinned=['4'])
        with self.assertRaises(ValueError):
            plan("pop et variété française sans textes violents", OPTIONS, generate)
        generate.assert_not_called()

    def test_contract(self):
        generate = Mock(return_value={k:ANSWER[k] for k in ("title","description")})
        self.assertEqual(plan(REQUEST, OPTIONS, generate), ANSWER)
        text, schema = generate.call_args.args
        self.assertIn('Genre · Jazz',text)
        self.assertNotIn('secret',text)
        self.assertNotIn('Sport',text)
        self.assertEqual(set(schema['required']),{'title','description'})
        self.assertFalse(schema['additionalProperties'])
        self.assertLess(len(str(schema)),350)

    def test_reported_prompts(self):
        name = "Rap d’anthologie"
        choices = [dict(name=f'Genre · Test {n}',count=n+1) for n in range(16)]
        choices[1] = dict(name='Genre · Rap',count=96)
        choices.append(dict(name=name,count=20))
        prompts = [
            ('Je veux 12 titres de rap des années 90.',1990,1999),
            ('Propose 12 titres de l’ambiance « Rap d’anthologie », sans restriction supplémentaire de date ou d’énergie.',None,None),
            ("Fais-moi douze morceaux de rap d'anthologie.",None,None),
            ('Choisis l’ambiance « Rap d’anthologie ». Sélectionne 12 titres de 1990 à 1999 inclus.',1990,1999),
            ("Douze titres de rap entre 1990 et 1999",1990,1999),
        ]
        for prompt,low,high in prompts:
            for gen in (Mock(return_value={'title':'Rimes','description':'Une sélection de rap.'}),
                        Mock(side_effect=TimeoutError()),Mock(side_effect=ValueError('secret')),
                        Mock(return_value={'name':None})):
                with self.subTest(prompt=prompt):
                    result = plan(prompt,choices,gen)
                    self.assertEqual(result['name'],name)
                    self.assertEqual(result['count'],12)
                    self.assertEqual((result['yearMin'],result['yearMax'],result['energyMin']),(low,high,None))
                    self.assertEqual(result.get('fallback',False),result['title']!='Rimes')
                    self.assertNotIn('secret',str(result))
                    self.assertNotIn('Test 0',gen.call_args.args[0])

    def test_exact_names_and_bounds(self):
        for name in ('Chanson à texte','Rock alternatif','Électro / French Touch','Route en famille'):
            result = plan(f'Propose vingt et un titres de l’ambiance « {name} ».',
                          [dict(name=name,count=42)],Mock(side_effect=RuntimeError()))
            self.assertEqual((result['name'],result['count']),(name,21))
        for prompt,count,low,high in [('quatre-vingt-douze titres de jazz des années 2000',92,2000,2009),
                                      ('jazz depuis 2005',None,2005,None),('jazz avant 2000',None,None,1999)]:
            result = plan(prompt,OPTIONS,Mock(return_value={}))
            self.assertEqual((result['count'],result['yearMin'],result['yearMax']),(count,low,high))

    def test_modern_rap(self):
        rows=[dict(name=n,count=35) for n in ('Genre · Rap','Rap d’anthologie','Hip-hop moderne')]
        for style in ('rap contemporain','rap récent','hip-hop actuel','hip hop moderne'):
            gen=Mock(return_value={'title':'Rap','description':'Une sélection.'})
            result=plan('20 titres de '+style,rows,gen)
            self.assertEqual((result['name'],result['count']),('Hip-hop moderne',20))
            gen.assert_called_once()
        with self.assertRaises(ValueError):
            plan('20 titres de rap contemporain',rows[:2],Mock())

    def test_no_broadening(self):
        generate = Mock(return_value={'title':'Jazz','description':'Du jazz.'})
        for prompt in ('12 titres de rap des années 90','12 titres de jazz français',
                       'du jazz à 120 BPM','12 titres de jazz sans voix','du jazz de 1999 à 1990',
                       '101 titres de jazz','0 titres de jazz','jazz énergie minimale 110',
                       'jazz et opéra','10 titres de jazz en anglais','15 minutes de jazz'):
            with self.subTest(prompt=prompt), self.assertRaises(ValueError):
                plan(prompt,OPTIONS,generate)
        generate.assert_not_called()
        with self.assertRaisesRegex(ValueError,'panne'):
            plan('pour danser',OPTIONS,Mock(side_effect=ValueError('panne')))
        with self.assertRaises(AssertionError):
            plan(REQUEST,OPTIONS,Mock(side_effect=AssertionError()))

    def test_activities_and_rare_themes(self):
        from playlist_engine import preview
        tracks=[dict(fileId=str(i),title='Chant' if i else 'Douce nuit',artist=str(i),
                     album='Chants de Noël' if not i else 'Set',playable=True,
                     durationMs=180000,traits={'steady'},energy=72,styles=[])
                for i in range(10)]
        profiles={'local':dict(available={t['fileId'] for t in tracks})}
        rows=suggestions(profiles,tracks,2026)
        for text,theme,n in [('musiques de noel','Noël',1),('sur la route','Sur la route',10),
                             ('pour le sport','Sport',10),('du son pour courir','Sport',10)]:
            plan_data=plan(text,rows,Mock(side_effect=TimeoutError()))
            self.assertEqual(plan_data['name'],theme)
            self.assertEqual(len(preview(theme,profiles,tracks,year=2026)['tracks']),n)
        gen=Mock(return_value=dict(title='Effort',description='On accélère.'))
        self.assertEqual(plan('du son qui bouge pour ma séance de vélo',rows,gen)['name'],'Sport')
        self.assertNotIn('Douce nuit',gen.call_args.args[0])
        extra=rows+[dict(name='Détente',count=4)]
        self.assertEqual(plan('un peu de musique pour me détendre après le travail',extra,gen)['name'],'Détente')
        with self.assertRaisesRegex(ValueError,'famille'):
            plan('en voiture avec mes enfants',extra,gen)
        classifier=Mock(return_value=dict(name='Détente',title='Soir',description='Ambiance douce.'))
        self.assertEqual(plan('accompagne ma lecture du soir',extra,classifier)['name'],'Détente')
        self.assertIn('lecture du soir',classifier.call_args.args[0])
        with self.assertRaisesRegex(ValueError,'Noël'):
            plan('musique de Noël',OPTIONS,Mock())

    def test_dashboard(self):
        tracks = [dict(fileId=str(i),artist=str(i),title=str(i),playable=True,
                       durationMs=180000,styles=['Jazz' if i<3 else 'Blues']) for i in range(10)]
        choices = suggestions({'local':dict(available={t['fileId'] for t in tracks},favorites={'1'})},
                              tracks,2026)
        self.assertEqual(choices[0],dict(name='Genre · Jazz',count=3))
        response = dict(ANSWER,count=None,yearMin=None,yearMax=None,energyMin=None)
        generate = Mock(return_value={k:response[k] for k in ("title","description")})
        self.assertEqual(plan('   ',choices,generate),response)
        self.assertEqual(set(generate.call_args.args[1]['properties']),{'title','description'})
        self.assertIn('Genre · Jazz',generate.call_args.args[0])
        for bad in [dict(response,name=choices[1]['name']),ANSWER]:
            with self.assertRaises(ValueError):
                plan('',choices,Mock(return_value=bad))

    def test_reject_before_generation(self):
        generate = Mock()
        for request in ('Va sur Spotify', 'Télécharge des albums', 'hors de ma bibliothèque',
                        'Utilise https://exemple.invalid', None, 'a'*801):
            with self.assertRaises(ValueError):
                plan(request,OPTIONS,generate)
        for choices in ([],OPTIONS*2,[dict(name='Jazz',count=False)],[dict(name='Jazz',count=0)]):
            with self.assertRaises(ValueError):
                plan('',choices,generate)
        generate.assert_not_called()

    def test_invalid_result(self):
        for result in (None, [], {}, dict(ANSWER,extra='x'),dict(ANSWER,name=None),
                       dict(ANSWER,name='Genre · jazz'),dict(ANSWER,title=' '),
                       dict(ANSWER,title='<b>Jazz</b>'),dict(ANSWER,description='x'*181),
                       dict(ANSWER,count=True),dict(ANSWER,count=101),dict(ANSWER,count=0),
                       dict(ANSWER,energyMin=70.0),dict(ANSWER,energyMin=-1),
                       dict(ANSWER,yearMin='1990'),dict(ANSWER,yearMax=1980)):
            with self.subTest(result=result), self.assertRaises(ValueError):
                plan('pour danser',OPTIONS,Mock(return_value=result))

    def test_filters(self):
        tracks = [dict(originalYear=1990,energy=60),dict(originalYear=1999,energy=99.5),
                  dict(originalYear=2000,energy=61),dict(originalYear=1991,energy=59),
                  dict(releaseYear=1991,energy=62),dict(originalYear=1992),
                  dict(originalYear=1992,energy=float('inf')),dict(energy=True)]
        before = deepcopy(tracks)
        self.assertEqual(filter_tracks(tracks,ANSWER),tracks[:2]+tracks[4:5])
        self.assertEqual(filter_tracks(tracks,dict(yearMax=1990)),tracks[:1])
        self.assertEqual(filter_tracks(tracks,dict(yearMin=2000)),tracks[2:3])
        self.assertEqual(filter_tracks(tracks,dict(energyMin=0)),tracks[:5])
        self.assertEqual(filter_tracks(tracks,{}),tracks)
        self.assertEqual(tracks,before)


if __name__=='__main__':
    unittest.main()
