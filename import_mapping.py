"""Explicit, reversible-in-preview assignment. Never trust paths or tags from the UI."""
import module_policy
import re
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import threading
import uuid

from flask import abort, request
from mutagen.flac import FLAC
from requests import RequestException

import editions
import pipeline as m
from checks import value, verify
from reuse import audio_key

preview_lock=threading.Lock()


def credit(entries):
    return ''.join((a.get('name') or a['artist']['name'])+a.get('joinphrase','') for a in entries)


def describe(files,rid,stamp):
    release=editions.remote('/'+rid,inc='recordings artist-credits release-groups labels')
    m.require(release.get('id')==rid,'Édition inattendue.')
    media=release['media']
    rows=[]
    for d,disc in enumerate(sorted(media,key=lambda x:x['position']),1):
        tracks=disc['tracks']
        m.require(disc['position']==d and tracks and len(tracks)==disc['track-count'],'Disque incomplet.')
        for n,t in enumerate(sorted(tracks,key=lambda x:x['position']),1):
            rec=t['recording']
            m.require(t['position']==n and rec['id'] and t['id'],'Position MusicBrainz ambiguë.')
            credits=t.get('artist-credit') or rec.get('artist-credit') or release['artist-credit']
            length=t.get('length') or rec.get('length')
            rows.append(dict(d=d,n=n,total=len(tracks),title=t['title'],recording=rec['id'],track=t['id'],
                             artist=credit(credits),artists=[a['artist']['id'] for a in credits],
                             seconds=length/1000 if length else None,medium=disc.get('format')))
    m.require(rows and len(rows)==len(files),
              f'{len(files)} FLAC pour {len(rows)} pistes. Choisis une édition complète avec le même nombre de pistes.')
    sources=[]
    for p in files:
        a=FLAC(p)
        def number(key):
            raw=value(a,key).split('/')[0]
            return int(raw) if raw.isdecimal() and len(raw)<6 else 0
        sources.append(dict(file=p.name,title=value(a,'title'),seconds=round(a.info.length,2),
                            d=number('discnumber'),n=number('tracknumber'),raw=value(a,'tracknumber'),
                            recording=value(a,'musicbrainz_trackid')))
    version=hashlib.sha256(json.dumps([stamp,sources,release],sort_keys=True).encode()).hexdigest()
    return dict(version=version,release=rid,album=release['title'],artist=credit(release['artist-credit']),
                sources=sources,rows=rows),release


def validate(order,size):
    m.require(isinstance(order,list) and len(order)==size and all(type(i) is int for i in order)
              and sorted(order)==list(range(size)),'Associe chaque FLAC une seule fois.')


def prepare(files,tmp,job):
    plan=job['mapping']
    rid=job['choice']
    view,r=describe(files,rid,job['stamp'])
    m.require(view['version']==plan['version'],'Source ou édition modifiée. Recommence les associations.')
    validate(plan['order'],len(files))
    dest=tmp/'tags'
    dest.mkdir()
    group=r.get('release-group') or {}
    labels=r.get('label-info') or []
    album=dict(album=r['title'],albumartist=view['artist'],date=r.get('date'),
               originaldate=group.get('first-release-date'),barcode=r.get('barcode'),
               label=[x['label']['name'] for x in labels if x.get('label')],
               catalognumber=[x['catalog-number'] for x in labels if x.get('catalog-number')],
               musicbrainz_albumid=rid,musicbrainz_releasegroupid=group.get('id'),
               musicbrainz_albumartistid=[a['artist']['id'] for a in r['artist-credit']],
               musicbrainz_albumcomment=r.get('disambiguation'),releasecountry=r.get('country'),
               releasestatus=r.get('status'),releasetype=group.get('primary-type'),disctotal=str(len(r['media'])))
    durations={}
    layout={}
    for i,(row,index) in enumerate(zip(view['rows'],plan['order']),1):
        src=files[index]
        a=FLAC(src)
        for k,expected in [(m.MB,rid),('musicbrainz_trackid',row['recording']),('musicbrainz_releasetrackid',row['track'])]:
            m.require(all(not v or v.lower()==expected for v in a.get(k,[])),
                      f'{src.name} · identifiant {k} incompatible avec cette association.')
        key=audio_key(src)
        m.require(key not in layout,'Flux audio en double.')
        layout[key]=dict(disc=row['d'],n=row['n'],discs=len(r['media']),total=row['total'],recording=row['recording'])
        if row['seconds']:
            durations[src.name]=round(abs(a.info.length-row['seconds']),2)
        out=dest/f'{i}.flac'
        shutil.copyfile(src,out)
        a=FLAC(out)
        if a.tags is None:
            a.add_tags()
        a.tags.clear()
        fields=dict(album,title=row['title'],artist=row['artist'],musicbrainz_artistid=row['artists'],
                    musicbrainz_trackid=row['recording'],musicbrainz_releasetrackid=row['track'],
                    media=row['medium'],discnumber=str(row['d']),tracknumber=str(row['n']),tracktotal=str(row['total']))
        a.update({k:v for k,v in fields.items() if v})
        a.save()
    m.require(verify(files,dest,multidisc=True)==rid,'Édition différente.')
    report=tmp/'distance.json'
    report.write_text(json.dumps(dict(release=rid,edition=r.get('disambiguation') or '',durations=durations)))
    m.apply_edition(m.flacs(dest),rid,report)
    return dest,rid,layout if len(r['media'])>1 else {},'Association manuelle · '+str(len(files))+' pistes.'


def can_choose(job):
    return bool(job and not job.get('submitted') and (job['status'] in ('review','error') or
        (job['status']=='waiting' and job.get('bulk') and not job.get('hashes'))))


def register(app,jobs,save,lock,wake):
    @app.post('/import/editions/<id>')
    def find_editions(id):
        import catalog
        import library_ui
        job=next((x for x in jobs() if x['id']==id),None)
        if not can_choose(job):
            abort(409)
        src=m.job_source(job)
        try:
            m.require(m.stamp(src)==job['stamp'],'Source modifiée. Relance l’analyse.')
            hint=job.get('sourceHint') or {}
            if not hint and src.is_dir():
                files=m.flacs(src)
                if files:
                    hint=m.source_hint(files[0])
            artist=hint.get('artist') or job.get('artist') or ''
            title=hint.get('album') or job.get('album') or ''
            title=re.sub(r'\s*[([](?:nouvelle édition|ré-?édition|deluxe|remastered|édition limitée)[)\]]$', '',title,flags=re.I)
            m.require(artist and title,'Tags artiste ou album absents. Utilise le lien de la parution.')
            related=[a for a in library_ui.albums.values() if
                     catalog.comparable(a['artist'])==catalog.comparable(artist) and
                     catalog.comparable(a['album'])==catalog.comparable(title)]
            album=dict(artist=artist,album=title,files=[f for a in related for f in a['files']])
            rows=editions.candidates(album,'',0)['rows']
            date=hint.get('date') or ''
            count=job.get('count')
            rows.sort(key=lambda r:(r['tracks']!=count,not date or r['date']!=date))
            return dict(artist=artist,album=title,rows=rows,count=count,date=date,
                        existing=[dict(id=a['id'],opus=a.get('opus',0)) for a in related])
        except (RequestException,KeyError,TypeError):
            return 'Recherche MusicBrainz indisponible. Réessaie plus tard.',502
        except (OSError,ValueError) as exc:
            return str(exc)[:240],422

    @app.post('/import/mapping/<id>')
    def map_tracks(id):
        if not module_policy.enabled('imports'):
            abort(403)
        body=request.get_json()
        if not isinstance(body,dict):
            abort(400)
        try:
            rid=str(uuid.UUID(str(body.get('release','')).strip().split('?')[0].rstrip('/').removeprefix('https://musicbrainz.org/release/')))
        except ValueError:
            return 'Indique une parution MusicBrainz précise.',400
        def current():
            job=next((x for x in jobs() if x['id']==id),None)
            if not can_choose(job):
                abort(409)
            return job
        job=current()
        src=m.job_source(job)
        if not preview_lock.acquire(False):
            return 'Une autre association est en cours.',409
        try:
            m.require(m.stamp(src)==job['stamp'],'Source modifiée. Relance l’analyse.')
            with tempfile.TemporaryDirectory(dir=m.bulk()) as temp:
                folder=m.source_folder(src,Path(temp)/'extrait')
                view,_=describe(m.flacs(folder),rid,job['stamp'])
            with lock:
                if not module_policy.enabled('imports'):
                    abort(403)
                if job!=current() or m.stamp(src)!=job['stamp']:
                    abort(409)
                if 'order' not in body:
                    return view
                validate(body['order'],len(view['rows']))
                m.require(body.get('version')==view['version'],'Aperçu périmé. Recommence les associations.')
                save(job,choice=rid,mapping=dict(order=body['order'],version=view['version']),manual=True,
                     status='queued',phase='Vérification des associations',progress=0,target=m.TARGET)
            wake.set()
            return '',204
        except (RequestException,KeyError,TypeError):
            return 'Édition MusicBrainz indisponible ou incomplète.',422
        except (ValueError,OSError) as exc:
            return str(exc)[:300],422
        finally:
            preview_lock.release()
