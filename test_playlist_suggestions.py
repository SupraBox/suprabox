"""Offline suggestions must be actionable for this listener."""
from playlist_engine import suggestions, preview, MIX
from playlist_profiles import styles, family_genres


def track(i, artist, genre):
    return dict(fileId=str(i), artist=artist, title=f'Œuvre {i}', playable=True,
                durationMs=180000, originalYear=2000, styles=styles([genre]),
                genres=family_genres([genre]))


def choices(tracks, **prefs):
    profiles = {'local':dict(available={t['fileId'] for t in tracks}, **prefs)}
    rows = suggestions(profiles, tracks, 2026)
    for row in rows:
        result = preview(row['name'], profiles, tracks, year=2026)
        assert result['tracks']
    return {r['name']:r['count'] for r in rows}


bach = [track(i, 'Bach', 'Baroque') for i in range(10)]
mozart = [track(i, 'Mozart', 'Classical') for i in range(10,20)]
rap = [track(i, 'Artiste '+str(i), 'Rap') for i in range(20,25)]
classics = bach + mozart
assert choices(classics) == {'Genre · Musique classique':20, 'Genre · Baroque':10}
assert len(preview('Genre · Musique classique', {'a':dict(available=[t['fileId'] for t in classics])},
                   classics, year=2026)['tracks']) == 20
assert choices([]) == {}
assert choices([track(0,'Mozart','')]) == {MIX:1}
assert choices([track(i,'A','Jazz fusion') for i in range(6)]) == {'Genre · Jazz fusion':6}
assert 'Rap d’anthologie' not in choices(classics + rap[:1])
assert next(iter(choices(classics + rap, favorites={'20','21'}))) == 'Rap d’anthologie'
assert choices(classics + rap, rejected={t['fileId'] for t in rap}) == choices(classics)
alias = dict(rap[0],fileId='copy')
assert choices([alias]+rap, rejected={'copy'}) == {'Rap d’anthologie':4}
assert choices([alias]+rap) == {'Rap d’anthologie':5}
ids = [t['fileId'] for t in classics+rap]
profiles = {u:dict(consent=['a','b'],available=ids if u=='a' else ids[:20]) for u in 'ab'}
assert all('Rap' not in r['name'] for r in suggestions(profiles, classics+rap, 2026))
print('Suggestions adaptées, Bach et Mozart, jazz, profils, exclusions et doublons OK')
