"""Quatre demandes fictives fixes pour comparer les réponses structurées en français.

Envoyer uniquement prompt et schema au modèle. Le client contrôle la structure
(valid), puis check compare chaque critère à la référence (success). Les cas
ne mesurent ni la qualité d’écoute, ni la pertinence sur un catalogue réel,
ni la sécurité familiale des morceaux. Les durées dépendent aussi du matériel,
du modèle déjà chargé et de l’ordre des essais. Comparer à conditions égales.
"""

_NAMES = ('Rock alternatif', 'Rap d’anthologie', 'Sport', 'Métal et Rock',
          'Hip-hop moderne', 'Route en famille', 'Électro / French Touch', 'Rap vénère')


def _case(slug, label, request, name, count=None, year_min=None, year_max=None, energy_min=None):
    properties = {
        'name': {'type': 'string', 'enum': list(_NAMES)},
        'count': {'type': ['integer', 'null'], 'minimum': 1, 'maximum': 100},
        'yearMin': {'type': ['integer', 'null'], 'minimum': 1000, 'maximum': 9999},
        'yearMax': {'type': ['integer', 'null'], 'minimum': 1000, 'maximum': 9999},
        'energyMin': {'type': ['integer', 'null'], 'minimum': 0, 'maximum': 100},
    }
    prompt = (
        'Classe cette demande de playlist. Réponds uniquement en JSON. '
        'Pour name, choisis exactement une ambiance parmi ' + ' ; '.join(_NAMES) + '. '
        'count est le nombre de titres. yearMin et yearMax sont les années incluses. '
        'energyMin est le minimum d’énergie sur 100. Mets null pour chaque nombre absent, '
        'sans déduire de valeur du style musical.\nDemande : ' + request
    )
    return dict(case=slug, label=label, prompt=prompt,
                schema=dict(type='object', properties=properties, required=list(properties),
                            additionalProperties=False),
                expected=dict(name=name, count=count, yearMin=year_min, yearMax=year_max,
                              energyMin=energy_min))


CASES = [
    _case('rap-90', 'Rap des années 90',
          'Je veux 12 titres de rap des années 90.',
          'Rap d’anthologie', 12, 1990, 1999),
    _case('metal', 'Métal à forte énergie',
          'Propose quinze morceaux de heavy metal sortis depuis 2005, avec au moins 80 sur 100 en énergie.',
          'Métal et Rock', 15, 2005, energy_min=80),
    _case('electro', 'French Touch avant 2010',
          'Fais-moi une sélection de French Touch sortie avant 2010, sans limite de titres.',
          'Électro / French Touch', year_max=2009),
    _case('famille', 'Trajet en famille',
          'Pour le trajet en voiture avec les enfants, choisis huit chansons adaptées à toute la famille.',
          'Route en famille', 8),
]


def check(case_dict, value):
    """Exact JSON keys, values and types. Python otherwise equates 12 and 12.0."""
    expected = case_dict['expected']
    return (isinstance(value, dict) and value.keys() == expected.keys()
            and all(type(value[k]) is type(v) and value[k] == v for k, v in expected.items()))
