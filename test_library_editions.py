from library_editions import describe,duration_possible
from itertools import permutations
from random import Random

def row(n, **kwargs):
    return dict(dict(n=n,disc=1,discs=1,total=2,release='cd',album='Album (Remastered)',
                     recording=str(n),root='archive',codec='FLAC'),**kwargs)

rows=[row(1),row(2),row(1,release='digital',root='library',codec='MP3',recording='other')]
info=describe(rows)
assert info['incomplete'] and info['distinctReleases'] and info['variants'][0]['remasterHint']
assert info['conflicts']==[dict(disc=1,n=1,field='recording',values=['1','other'])]
assert not describe(rows[:2])['incomplete']
assert describe([row(1,discs=2,total=1)])['incomplete']
assert describe([row(1,total=0)])['variants'][0]['issues']==['unknown-total']
assert 'duplicate' in describe([row(1),row(1)])['variants'][0]['issues']
rng=Random(81)
for _ in range(200):
    a=sorted(rng.randrange(12) for _ in range(5))
    b=sorted(rng.randrange(12) for _ in range(5))
    best=max(sum(abs(x-y)<=3 for x,y in zip(a,p)) for p in permutations(b))
    assert duration_possible(a,b)==(best>=4)
print('Éditions, divergences, pistes absentes et borne de rapprochement OK')

pair=[row(9,id='f',row='f',trackid='a'),row(1,disc=2,row='f',recording='9',release='other',trackid='b')]
assert not describe(pair)['conflicts']
assert describe([pair[0],dict(pair[1],recording='diff')])['conflicts'][0]['n']==9
assert describe([pair[0],dict(pair[1],release='cd')])['conflicts'][0]['field']=='trackid'
