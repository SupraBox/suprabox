"""Synthetic 15 + 6 album. Real codecs and fingerprints, offline MusicBrainz."""
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import uuid
from unittest.mock import patch
import requests
from types import SimpleNamespace
from beets import config
from beets.library import Item
from beets.autotag.hooks import AlbumInfo,TrackInfo
from beets.autotag.match import AlbumMatch
from mpscore import SupraBoxScorePlugin
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
import pipeline as m
import catalog
import maintenance
import corrections
import editions

cd='00000000-0000-4000-8000-000000000001'
digital='00000000-0000-4000-8000-000000000002'


def reject(fn):
    try:
        fn()
    except ValueError:
        return
    raise AssertionError('Validation attendue')


with TemporaryDirectory() as tmp:
    for name in ('STATE','ARCHIVE','LIBRARY'):
        folder=Path(tmp)/name
        folder.mkdir()
        setattr(m,name,folder)
    media=[]
    ids={}
    hashes={}
    for d,count in enumerate((15,6),1):
        tracks=[]
        media.append(dict(position=d,tracks=tracks))
        for n in range(1,count+1):
            i=len(ids)+1
            rec=ids[d,n]=str(uuid.uuid4())
            src=m.ARCHIVE/f'{d}-{n}.flac'
            dst=m.LIBRARY/f'{d}-{n}.opus'
            m.run(['ffmpeg','-loglevel','error','-f','lavfi','-i',
                   f'aevalsrc=0.25*sin(6.283*t*({240+70*i}+90*sin(2*t)))+0.2*sin({2200+i*90}*t+300*sin(t*4)):d=13:s=48000',
                   '-ac','2',src])
            title='Petite Comète' if i==15 else f'Chanson {i}'
            if i==16:
                title='Le satellite (live)'
            tracks.append(dict(position=n,title=title,recording=dict(id=rec),length=13000))
            tags=dict(album='Deux lunes de papier',artist='L’Orbite Test',date='2006',discnumber=str(d),disctotal='2',
                      tracknumber=str(n),tracktotal=str(count),musicbrainz_trackid=rec,title=title,musicbrainz_albumid=cd)
            if i==16:
                tags.update(composer=['Alpha','DJ Beta','Gamma','Delta'],composersort='Alpha; Beta, DJ; Gamma; Delta',
                            lyricist='Paroles FLAC',arranger='Arrangement FLAC',remixer='Remix FLAC',merchant='Shop')
            if i==1:
                tags.update(composer='Ancien',composersort='Ancien tri')
            a=FLAC(src)
            a.update(tags)
            a.save()
            m.run(['ffmpeg','-loglevel','error','-i',src,'-c:a','libopus',dst])
            a=OggOpus(dst)
            if i==16:
                tags.update(composer=['Crédit Opus'],composersort='Opus, Crédit',lyricist='Paroles Opus')
            tags.update(musicbrainz_albumid=digital,title=f'Autre {i}' if i<=9 else title.lower() if i==15 else title)
            a.update(tags)
            a.save()
            for p in (src,dst):
                hashes[p]=m.digest(p)
    files=list(catalog.scan({},lambda _:None)['files'].values())

    def group(rows):
        result=catalog.groups(rows)
        assert len(result)==1
        return next(iter(result.values()))

    album=group(files)
    e=album['evidence']
    assert (e['ok'],e['lengths'],e['titles'],e['titleMismatches'],e['titleStyles'])==(21,21,12,9,1),e
    assert album['issue'] and album['audioVersion']
    reject(lambda:catalog.approve(album,'stale',True))
    catalog.approve(album,album['audioVersion'],True)
    album=group(files)
    assert album['audioConfirmed'] and not album['issue']
    catalog.approve(album,album['audioVersion'],False)
    reject(lambda:maintenance.stage(album,'opus',None,lambda _:None))
    catalog.approve(album,album['audioVersion'],True)
    recode=maintenance.stage(album,'opus',None,lambda _:None)
    for row in recode['items']:
        assert catalog.position(row['source'])==catalog.position(row['target'])
        assert OggOpus(m.STATE/'preview'/row['file'])[m.MB]==[digital]
    shutil.rmtree(m.STATE/'preview')
    op=[f for f in files if f['codec']=='Opus']
    left=[f for f in files if f['codec']=='FLAC']
    for bad in (op[:-1],[dict(op[0],fp=op[1]['fp'])]+op[1:],op+[dict(op[0],id='extra')],
                [dict(op[0],fp=op[1]['fp']),dict(op[1],fp=op[0]['fp'])]+op[2:]):
        invalid=group(left+bad)
        assert invalid['issue'] and not invalid['audioVersion']
    assert catalog.title_change('Oui !','oui')=='style'
    with patch('editions.remote',return_value=dict(id=cd,title='Deux lunes de papier',media=media)):
        comparison=editions.compare(album,cd)
        assert sum(row['sources']['Opus']['sameTitle'] for row in comparison['rows'])==12
    with patch('corrections.lookup',side_effect=requests.ConnectionError):
        data=corrections.compare(album,True)
        assert data['notes'] and all(row['pair'] for row in data['rows'])
    key=corrections.remember('album',dict(data,albumId=album['id']))
    job=corrections.simulate(dict(selections=[dict(key=key,target='FLAC',source='Opus',fields=['title'])]))
    assert len(job['items'])==10 and sum(r['titleChange']=='different' for r in job['items'])==9
    assert [(r['disc'],r['n']) for r in job['items'] if r['titleChange']=='style']==[(1,15)]
    assert all(m.digest(p)==h for p,h in hashes.items())
    job.update(id='correction',status='pending')
    corrections.apply(job)
    assert sum(m.digest(p)!=h for p,h in hashes.items())==10
    corrections.restore(job)
    assert all(m.digest(p)==h for p,h in hashes.items())

    class Distance(float):
        tracks={}

    def fake_import(inputs,tmp,tagged,choice):
        # Replace the remote lookup only. Exercise the Beets match, report and writer.
        config['per_disc_numbering']=True
        mapping={}
        for p in inputs.iterdir():
            out=tagged/p.name
            shutil.copyfile(p,out)
            item=Item.from_path(str(out))
            d,n=item.disc,item.track
            i=n+(15 if d==2 else 0)
            mapping[item]=TrackInfo(index=i,medium=d,medium_index=n,medium_total=15 if d==1 else 6,
                title=f'Commun {d}-{n}',track_id=ids[d,n],composers=None if i==16 else [f'Auteur {i}'])
        info=AlbumInfo(list(mapping.values()),album_id=choice,album='Deux lunes de papier',artist='L’Orbite Test',mediums=2)
        match=AlbumMatch(Distance(.01),info,mapping)
        plugin=SupraBoxScorePlugin()
        plugin.config['report']=str(tmp/'distance.json')
        plugin.capture(SimpleNamespace(match=match))
        report=json.loads((tmp/'distance.json').read_text())
        assert all(report['trackTags']['16'][k] is None for k in ('COMPOSER','COMPOSERSORT'))
        match.apply_metadata()
        for item,track in mapping.items():
            item.write()
            if track.index==16:
                tag=(FLAC if item.path.endswith(b'.flac') else OggOpus)(item.path)
                assert tag.get('composer') and tag.get('composersort')
                print(tag.__class__.__name__,'2-01 après Beets',tag.get('composer'),tag.get('composersort'))

    album=group(catalog.scan({},lambda _:None)['files'].values())
    with patch('pipeline.beet_import',fake_import):
        plan=maintenance.stage_both(album,digital,lambda _:None)
    assert len(plan['items'])==42
    assert plan['release']==digital
    for row in plan['items']:
        f=row['source']
        if catalog.position(f)!=(2,1):
            continue
        preview=m.STATE/'preview'/row['file']
        reader=FLAC if f['codec']=='FLAC' else OggOpus
        original=reader(catalog.checked(f))
        copy=reader(preview)
        print(f['codec'],'copie 2-01',copy.get('composer'),copy.get('composersort'))
        for field in ('composer','composersort','lyricist','arranger','remixer'):
            assert copy.get(field)==original[field] and field not in row['changes'],(field,row['changes'])
        assert 'merchant' not in copy
    maintenance.publish(plan)
    assert OggOpus(m.LIBRARY/'2-1.opus')['composer']==['Crédit Opus']
    assert FLAC(m.ARCHIVE/'1-1.flac')['composer']==['Auteur 1']
    assert 'composersort' not in FLAC(m.ARCHIVE/'1-1.flac')
    corrections.restore(json.loads((corrections.folder()/plan['id']/'journal.json').read_text()))
    assert all(m.digest(p)==h for p,h in hashes.items())
    print('L’Orbite Test · 21/21 audio, 12/21 titres, 9 + 1, simulation, édition commune et restaurations OK')
