"""Fictional genre labels, optional annotations and simulated cache only."""
from unittest.mock import patch

import library_ui
import playlist_audio
import playlist_catalog
import playlist_engine as engine
import playlist_profiles as profiles

name = 'Métal et Rock'


def track(fid, label, **extra):
    return dict(fileId=fid, artist='Groupe '+fid, title='Titre '+fid, genres=[label],
                durationMs=180000, playable=True, **extra)


def inventory(rows):
    with patch.object(playlist_catalog,'tracks',return_value=rows), \
         patch.object(library_ui,'data',{'files':{}}), \
         patch.object(playlist_audio,'cached_many',return_value={}), \
         patch.object(profiles.community,'get',return_value=None):
        return profiles.inventory()


def ids(draft):
    return [t['fileId'] for t in draft['tracks']]


def listener(rows, **prefs):
    return {'local':dict(available={t['fileId'] for t in rows},**prefs)}


def select(rows, people=None, **options):
    return engine.preview(name,people or listener(rows),rows,year=2026,**options)


strong = [track(str(i),g) for i,g in enumerate([
    'Thrash Métal','Hard-Rock','Metalcore','Deathcore','Nu Metal','Métal progressif',
    'Stoner Rock','Heavy Metal','Black Metal','Post-Metal','Punk Rock','Grunge'])]
off = [track('off'+str(i),g,energy=95,traits=['steady']) for i,g in enumerate([
    'Variété française / Rock','Pop Rock','Pop/Rock','Rock français','Soft Rock',
    'Folk Rock','Chanson; Rock','Rock & Roll','Indie Rock','Rock alternatif','Country Rock'])]
weak = [track('weak'+str(i),'Rock',features={'energy':78,'traits':['steady']}) for i in range(12)]
rows = inventory(strong+off+weak+[track('metal','Métal')])
fav = listener(rows,favorites={t['fileId'] for t in off+weak}|{'metal'})
draft = select(rows,fav,count=12)
assert set(ids(draft))=={t['fileId'] for t in strong},draft
assert 'élargie' not in str(draft)
assert all(t['reasons'][0].startswith('Genre indiqué') for t in draft['tracks'])
assert not any(t.get('energy') is not None for t in rows[:12])
assert not ids(select(inventory(off+weak)))
assert not any(t['name']==name for t in engine.suggestions(fav,inventory(weak),2026))
small = inventory(strong[:4]+weak)
draft = select(small,count=12)
assert len(ids(draft))==5 and ids(draft)[-1].startswith('weak'),draft
assert '1/5' in str(draft['warnings'])
assert next(t['count'] for t in engine.suggestions(listener(small),small,2026) if t['name']==name)==5
for kwargs in ({},{'energy':99},{'traits':['steady']},{'energy':80,'traits':['steady','breaks']}):
    assert not engine.eligible(name,dict(genres={'rock'},**kwargs),2026)
assert engine.eligible(name,dict(genres={'rock'},traits=['riff'],energy=15),2026)
assert engine.eligible(name,dict(genres={'metal'}),2026)
assert not engine.eligible(name,dict(genres={'metalcore'},traits=['skit']),2026)
assert engine.eligible('Rock alternatif',inventory([track('alt','Indie Rock')])[0],2026)
assert engine.eligible('Pop actuelle',inventory([track('pop','Pop Rock',originalYear=2025)])[0],2026)

# Pins, rights, vetoes, duplicate versions, artist limits and rotation.
rows = inventory(strong+off+weak+[dict(strong[0],fileId='copy')])
people = listener(rows,rejected={'0'})
people['local']['available'].remove('1')
first = select(rows,people,count=4,pinned=['2'],excluded=['3'])
assert ids(first)[0]=='2' and not set(ids(first)) & {'0','copy','1','3'}
renewed = select(rows,people,count=4,pinned=['2'],excluded=['3'],prior=first['tracks'],discovery=100)
assert set(ids(first)) & set(ids(renewed))=={'2'}
assert not any(i.startswith(('weak','off')) for i in ids(renewed))
for pin in ('1','3','copy','off0'):
    try:
        select(rows,people,pinned=[pin],excluded=['3'])
    except ValueError:
        pass
    else:
        raise AssertionError(pin)
artists = inventory([dict(t,artist='A' if i<6 else 'B') for i,t in enumerate(strong)])
assert len(ids(select(artists)))==4
print('Métal et Rock: targeted 12/12, limited fallback, rights, rotation and diversity OK')
