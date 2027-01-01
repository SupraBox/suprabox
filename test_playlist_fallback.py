"""Offline recommendations with ordinary library tags and no personal history."""
import playlist_engine as engine
from playlist_profiles import family_genres

def track(i,g,year=2000,**data):
    return dict(fileId=str(i),artist='Artiste '+str(i),title='Piste '+str(i),
                playable=True,durationMs=180000,originalYear=year,
                genres=family_genres([g]),**data)

def select(name,tracks,**kwargs):
    return engine.preview(name,{'local':dict(available=[t['fileId'] for t in tracks],**kwargs)},
                          tracks,year=2026)

rap=[track(i,'Rap français / Hip Hop') for i in range(25)]
rock=[track(i,'Thrash Métal; Hard Rock') for i in range(25,50)]
for style,tracks in [('Rap d’anthologie',rap),('Métal et Rock',rock)]:
    result=select(style,rap+rock,rejected={'0','25'},favorites={'1','26'})
    ids=[t['fileId'] for t in result['tracks']]
    assert len(set(ids))==20 and ids[0]==tracks[1]['fileId']
    assert set(ids)<={t['fileId'] for t in tracks[1:]}
    assert '20/20' in result['warnings'][-1]
    assert 'classique' not in result['tracks'][0]['reasons'][0] or 'non confirmé' in result['tracks'][0]['reasons'][0]
assert not select('Rap d’anthologie',[track(1,'rap',2025)])['tracks']
assert not select('Rap d’anthologie',[track(1,'rap',None)])['tracks']
assert select('Rap d’anthologie',[track(1,'rap',None,releaseYear=2008)])['tracks']
assert not select('Hip-hop moderne',[track(1,'hip-hop',None,releaseYear=2025)])['tracks']
assert select('Hip-hop moderne',[track(1,'hip-hop',2024)])['tracks']
assert not select('Rap vénère',rap)['tracks']
assert not select('Route en famille',rock)['tracks']
assert not select('Route en famille',[track(1,'rock',explicit=True,familyApproved=True,energy=60)])['tracks']
assert not select('Chanson à texte',[track(1,'chanson',traits=['instrumental'])])['tracks']
assert not select('Rock alternatif',rock)['tracks']
assert not select('Sport',rock)['tracks']
assert not select('Métal et Rock',[track(1,'rock',traits=['skit'])])['tracks']
print('Rap et rock 20/20, favoris, refus, années et familles OK')
