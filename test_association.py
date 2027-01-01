from unittest.mock import patch
from catalog import groups,align,approve
import maintenance


def tracks(codec,release):
    return [dict(id=release+str(i),root='archive' if codec=='FLAC' else 'library',
                 artist='Artist',album='Disc',year='2000',release=release,codec=codec,
                 title='Song '+str(i),n=i,disc=1,discs=1,total=5,recording='',trackid='',
                 seconds=i*50,rel='Band/Album/'+str(i),channels=2,bits=16,rate=44100,
                 kbps=250,gain=True) for i in range(1,6)]


left=tracks('FLAC','left')
right=tracks('Opus','right')
for f in left:
    f['album']+=' (Remastered)'
    f['title']+=' (Remastered)'
right[0]['n'],right[1]['n']=2,1
result=groups(left+right)
assert len(result)==1
album=next(iter(result.values()))
assert not album['exact'] and album['issue'] and album['match']['count']==5
assert not any('titleMismatchWith' in f for f in album['files'])
assert all(f['row']=='left'+f['id'][-1] for f in album['files'])
assert len(groups(left+right+tracks('Opus','third')))==3
right[-1]['seconds']+=9
album=next(iter(groups(left+right).values()))
assert album['match']['count']==4
assert next(f for f in album['files'] if f['id']=='right5')['row']=='right5'
right[-2]['seconds']+=10
assert len(groups(left+right))==2
assert len(groups(left[:2]+right[:2]))==2
print('Rapprochements indicatifs, pistes inversées, ambiguïtés et durées OK')

masters=tracks('FLAC','same')
copies=tracks('Opus','same')
for f in copies:
    f['id']='opus'+str(f['n'])
masters[1]['title']='Track 2'
copies[1]['title']='Sdk'
copies[2]['title']='SONG 3'
album=next(iter(groups(masters+copies).values()))
assert album['evidence']['titles']==4
assert [(f['title'],f['titleMismatchWith']) for f in album['files'] if 'titleMismatchWith' in f]==[('Track 2','opus2')]
assert not any('titleMismatchWith' in f for f in next(iter(groups(masters).values()))['files'])
print('Divergence ciblée FLAC et Opus OK')


def fingerprint(x,y):
    return ('ok',100) if x.get('fp') and x['fp']==y.get('fp') else ('different',10)


with patch('catalog.acoustic.check',fingerprint):
    for artist,first,second in [
        ('Dua Lipa','Dua Lipa (complete edition)','Dua Lipa'),
        ('Muse','Origin of Symmetry (XX Anniversary RemiXX)','Origin of Symmetry'),
        ('OrelSan','Le Chant des sirènes','Le Chant des sirènes'),
        ('Pink Floyd','The Wall','The Wall')]:
        left=tracks('FLAC','cd')
        right=tracks('Opus','digital')
        for i,(x,y) in enumerate(zip(left,right)):
            x.update(artist=artist,album=first,disc=1+i//3,discs=2,n=1+i%3,total=3 if i<3 else 2,
                     fp=str(i),stamp=[1,2],seconds=120)
            y.update(artist=artist,album=second,year='2018',title='Digital '+str(i),fp=str(i),stamp=[1,2],seconds=120)
        assert len(align(left,right,by_position=True))==3
        result=groups(left+right)
        assert len(result)==1
        a=next(iter(result.values()))
        assert a['match']['count']==a['evidence']['ok']==5 and not a['exact']
        assert a['positionIssue'] and a['issue'] and not a['audioVersion']
        assert all(f['row']=='cd'+f['id'][-1] for f in a['files'])
        for action in (lambda:approve(a,None,True),lambda:maintenance.stage_both(a,'cd',print),
                       lambda:maintenance.stage(a,'opus',None,print)):
            try:
                action()
                raise AssertionError('Rapprochement indicatif utilisé pour écrire')
            except ValueError:
                pass
        assert len(groups(left+[dict(f,fp='wrong') for f in right]))==2
        assert len(groups(left+[dict(f,fp=None) for f in right]))==2
        assert len(groups(left+[dict(f,fp='3') if i==4 else f for i,f in enumerate(right)]))==2
        assert len(groups(left+right+[dict(f,release='third',id='third'+f['id']) for f in right]))==3
    for i,f in enumerate(right):
        f.update(disc=1+i//3,discs=2,n=1+i%3,total=3 if i<3 else 2)
    right[0]['n'],right[1]['n']=2,1
    a=next(iter(groups(left+right).values()))
    assert a['evidence']['ok']==5 and a['positionIssue'] and not a['audioVersion']
print('Découpages et ordres différents, ambiguïtés et blocages OK')


# A single known MBID can supply a missing identity. Multiple candidates cannot.
def artist_fixture(name,aid,rel,codec='FLAC'):
    return [dict(f,artist=name,artistId=aid,album=rel,stamp=[42,1]) for f in tracks(codec,rel)]
with patch('catalog.approvals',return_value={}):
    x=artist_fixture('OrelSan','one','first')
    y=artist_fixture('Orelsan','one','second','Opus')
    z=artist_fixture('ORELSAN','','third')
    items=list(groups(x+y+z).values())
    assert len(items)==3 and len({a['artistGroup'] for a in items})==1
    assert all(a['displayArtist']=='Orelsan' for a in items) and x[0]['artist']=='OrelSan'
    other=artist_fixture('Orelsan','two','fourth')
    assert len({a['artistGroup'] for a in groups(x+y+z+other).values()})==3
    assert len({a['artistGroup'] for a in groups(x+artist_fixture('Orélsan','','alt')).values()})==2
    for f in x+other:
        f.update(release='',album='Same Name')
    assert len(groups(x+other))==2
print('Case grouping, MBID ambiguity, accents and original tags OK')

# Partial selection vs. two complete releases with bonus tracks.
def album_copy(codec,count,positions):
    return [dict(tracks(codec,codec)[0],id=codec+str(n),n=n,total=count,
                 title='Song '+str(n),seconds=30+n*10,rel='Band/Album/'+str(n),
                 recording=str(n),stamp=[1]) for n in positions]

with patch('catalog.acoustic.check',return_value=('ok',.99)):
    flac=album_copy('FLAC',18,range(1,19))
    opus=album_copy('Opus',16,range(1,17))
    a,=groups(flac+opus).values()
    c=a['evidence']['coverage']
    assert c['kind']=='editions' and c['shared']==16 and [x['n'] for x in c['extra']]==[17,18]
    assert a['issue'] and not a['audioVersion'] and a['evidence']['state']!='ok'
    flac=[dict(f,release='') for f in album_copy('FLAC',0,[1,4])]
    opus=album_copy('Opus',7,[1,4])
    a,=groups(flac+opus).values()
    assert a['evidence']['coverage']==dict(kind='partial',expected=7,missing=[2,3,5,6,7],shared=2)
    assert a['issue'] and not a['audioVersion']
    opus[0]['total']=6
    a,=groups(flac+opus).values()
    assert not a['evidence'].get('coverage')
