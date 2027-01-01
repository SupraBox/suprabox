"""Private playlist drafts. Register bp behind SupraBox's authentication and CSRF guard."""
import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager, closing
from datetime import date

from flask import Blueprint, abort, current_app, g, jsonify, request
import pipeline
import performance
import personal
import personal_access as privacy
import playlist_engine as engine
import playlist_dates
import playlist_ai
import ollama_client
import playlist_profiles as source

bp = Blueprint('playlists', __name__)


def access():
    if not hasattr(g,'playlist_scope'):
        account = privacy.account()
        provider = current_app.config.get('PLAYLIST_ACCESS')
        if provider:
            scope = provider()
            if not scope or not scope.get('actor') or not scope.get('profileIds'):
                abort(403)
        else:
            owner = privacy.owner()
            profiles = [owner['actor']] if owner and owner.get('actor') else ['local']
            scope = dict(actor=account,profileIds=profiles)
        # Capture the account for the explicitly scheduled mix worker (no request there).
        g.playlist_scope = dict(scope,accountKey=account,
                                profileIds=list(dict.fromkeys([*scope['profileIds'],'local'])))
    return g.playlist_scope


@contextmanager
def database():
    folder = pipeline.STATE/'playlists'
    folder.mkdir(mode=0o700,exist_ok=True)
    actor = access()['accountKey']
    with performance.measure('sqlite'), closing(sqlite3.connect(folder/'private.sqlite')) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS drafts
            (actor TEXT,id TEXT,rev INTEGER,saved INTEGER,created INTEGER,body TEXT,
             PRIMARY KEY(actor,id,saved))""")
        db.execute('CREATE TABLE IF NOT EXISTS notes (actor TEXT,id TEXT,stamp TEXT,body TEXT,PRIMARY KEY(actor,id))')
        db.execute('''CREATE TABLE IF NOT EXISTS weekly
                      (actor TEXT,id TEXT,weekday INTEGER,discovery INTEGER,last_day INTEGER,
                       PRIMARY KEY(actor,id))''')
        db.execute('CREATE TABLE IF NOT EXISTS rotations(actor TEXT,id TEXT,spec TEXT,PRIMARY KEY(actor,id))')
        db.execute('CREATE TABLE IF NOT EXISTS generations(actor TEXT,id TEXT,rev INTEGER,created INTEGER,body TEXT,PRIMARY KEY(actor,id,rev))')
        privacy.migrate_drafts(db)
        yield db, actor


def strings(value,limit=150):
    if (not isinstance(value,list) or len(value)>limit or
            any(not isinstance(f,str) or not 1<=len(f)<=256 for f in value)
            or len(set(value))!=len(value)):
        raise ValueError('Liste invalide.')
    return value


def reference(data):
    key,rev = data.get('draftId'),data.get('revision')
    if not isinstance(key,str) or not re.fullmatch('[a-f0-9]{32}',key) or type(rev)!=int or not 0<rev<2**63:
        abort(400)
    return key,rev


def for_profiles(ids, tracks):
    if ids==['local']:
        tracks = [dict(t,traits=t['traits'] | (set(t['notes'])-{'family'}),
                       familyApproved='family' in t['notes'] or t.get('familyApproved') is True)
                  if t.get('notes') else t for t in tracks]
    return tracks


def calculate(options, tracks, recent=(), *, selection_year=None):
    ids = strings(options.get('profileIds'),12)
    name = options.get('name')
    count = options.get('count',20)
    if not ids or not isinstance(name,str) or type(count)!=int or not 1<=count<=150:
        raise ValueError('Intention, profils ou longueur invalides.')
    examples = options.get('examples',[])
    if isinstance(examples,dict):
        if not examples.keys()<=set(ids):
            abort(400)
        for items in examples.values():
            strings(items,20)
    else:
        strings(examples,20)
    tracks = for_profiles(ids, tracks)
    profiles = source.profiles(ids,access(),tracks,examples)
    if 'zone' in options:
        import insights
        allowed=insights.zone_ids(options['zone'])
        for profile in profiles.values():
            profile['available']=allowed.intersection(profile['available'])
    if options.get('filters'):
        allowed = {t['fileId'] for t in playlist_ai.filter_tracks(tracks,options['filters'])}
        # Keep the entire version graph for checking rejected recordings.
        for profile in profiles.values():
            profile['available'] = allowed.intersection(profile['available'])
    for profile in profiles.values():
        profile.setdefault('rejected',set()).update(recent)
    order = options.get('order')
    filters = options.get('filters') or {}
    dated = bool(filters.get('yearMin') or filters.get('yearMax'))
    result = engine.preview(name, profiles, tracks, year=selection_year or date.today().year, count=count, dated=dated,
                          excluded=strings(options.get('excluded',[]),500),
                          pinned=strings(options.get('pinned',[])),
                          prior=options.get('_prior'),discovery=options.get('_discovery',50),
                          order=strings(order) if order is not None else None)
    if dated:
        indexed = {t['fileId']:t for t in tracks}
        estimated = 0
        for row in result['tracks']:
            t = indexed[row['fileId']]
            original = playlist_dates.normalize(t.get('originalYear'))
            estimated += int(original is None)
            label = 'Année originale' if original else 'Année d’édition'
            row['reasons'].append(f"{label} · {playlist_dates.year(t)}")
        if estimated:
            result['warnings'].append(f"Année d’édition utilisée pour {estimated}/{len(result['tracks'])} titres faute d’année originale. Une réédition peut être plus récente.")
    return result


def presentation(options, result):
    if 'zone' in options:
        result['zone']=options['zone']
    if options.get('filters'):
        result['filters'] = options['filters']
    result.update(title=options.get('title') or result['name'],
                  description=options.get('description',''))
    return result


def edit_presentation(data, options):
    for field,limit in (('title',120),('description',1000)):
        if field not in data:
            continue
        value = data[field]
        if isinstance(value,str) and field=='description':
            value = value.replace('\r\n','\n')
        if (not isinstance(value,str) or len(value)>limit or
                any(not c.isprintable() and not (field=='description' and c=='\n') for c in value)):
            label = 'Titre' if field=='title' else 'Description'
            raise ValueError(f'{label} invalide ({limit} caractères maximum).')
        options[field] = value.strip()


def selection_year(options, created):
    # Older revisions only record their creation timestamp. A rename or restore
    # must keep the original selection year, while a renewal starts a new one.
    return options.get('_selectionYear') or (date.fromtimestamp(created).year if created else date.today().year)


def checked(body, tracks, created=None):
    options, result = json.loads(body)
    # Revalidate the exact selection, without replacing it when preferences change.
    order = [t['fileId'] for t in result['tracks']]
    if not order:
        raise ValueError('Aucun titre à enregistrer.')
    # A shift of the medians must not hide a previously saved generation.
    snapshot=dict(options)
    snapshot.pop('zone',None)
    updated = calculate(dict(snapshot, pinned=order, order=order, count=len(order)),tracks,
                        selection_year=selection_year(options,created))
    if len(updated['tracks'])!=len(order):
        raise ValueError('Sélection incomplète.')
    for old,new in zip(result['tracks'],updated['tracks']):
        if any(old[k]!=new[k] for k in ('fileId','recordingId','artist','title','durationMs')):
            raise ValueError('Catalogue modifié. Recalcule la sélection.')
    return presentation(options,result)


@bp.errorhandler(ValueError)
def invalid(error):
    return jsonify(error=str(error)),400


@bp.errorhandler(PermissionError)
def denied(error):
    return jsonify(error='Profil ou accord indisponible.'),403


@bp.get('/playlists')
def page():
    return current_app.send_static_file('playlists.html')


def publication_states(owner, actor, drafts):
    """Compare local revisions to last verified publication without a remote write."""
    if not owner or not all(owner.get(k) for k in ('serverId','url','actor')):
        return {}
    import playlist_sync as sync
    server = sync.fingerprint([owner['url'].rstrip('/'),owner['serverId']])
    try:
        links = sync.load(actor)['links']
    except (OSError,ValueError,KeyError):
        return {}
    states = {}
    for draft in drafts:
        key = draft['draftId']
        binding = sync.fingerprint([server,owner['actor'],key])
        link = links.get(binding)
        if link and link.get('baseline') and link.get('scope'):
            states[key] = 'review' if 'pending' in link or link['scope']!=sync.consent_key(binding,draft,draft) else 'linked'
            if ('pending' not in link and link.get('profiles')==draft['profileIds']
                    and draft['profileIds'] in (['local'],[owner['actor']])):
                draft['linked'] = sync.renewal_token(binding,link)
    return states


def _playback_variants(drafts):
    """Enrich personal responses only, outside storage and publication checks."""
    import library_ui
    from source_selection import playback_sources
    index = library_ui.data['files']
    tracks = []
    for draft in drafts:
        # Only use files already selected and authorised for this account.
        covers = {}
        for track in draft['tracks']:
            fid = track['fileId']
            f = index.get(fid)
            if not f:
                continue
            album = f.get('release') or ((f.get('artist'), f['album']) if f.get('album') else fid)
            if f.get('album'):
                track['album'] = f['album']
            if len(covers) < 3:
                covers.setdefault(album, fid)
        if covers:
            draft['coverIds'] = list(covers.values())
        ids = draft.get('profileIds', [])
        if len(ids) != 1 or (ids != ['local'] and current_app.config.get('PLAYLIST_ACCESS')):
            continue
        for track in draft['tracks']:
            if index.get(track['fileId'], {}).get('codec'):
                tracks.append(track)
    if tracks:
        playback_sources(tracks, index)


@bp.get('/api/playlists')
def index():
    scope = access()
    names = {'local':'Bibliothèque', **source.jelly_config.connection()['users']}
    profiles = [dict(id=u,name=names[u]) for u in scope['profileIds'] if u in names]
    drafts, unavailable = [], []
    owner = privacy.owner()
    with database() as (db,actor):
        rows = db.execute('SELECT id,body,created FROM drafts WHERE actor=? AND saved=1 ORDER BY created DESC',(actor,)).fetchall()
    try:
        tracks = local_inventory() if rows else []
    except (ValueError,OSError):
        tracks = []
    for key,body,created in rows:
        try:
            drafts.append(checked(body,tracks,created))
        except (ValueError,PermissionError,KeyError,TypeError) as exc:
            # Show only an account-owned label. Never use stale tracks for playback or export.
            item = dict(draftId=key,reason='access' if isinstance(exc,PermissionError) else 'catalog')
            try:
                opts, saved = json.loads(body)
                ids = opts['profileIds']
                if len(ids)==1:
                    item['title'] = opts.get('title') or saved['name']
                if isinstance(exc,source.StaleProfile) and owner and ids==[owner['actor']]:
                    item.update(reason='refresh',profile=ids[0])
            except (KeyError,TypeError,ValueError):
                pass
            unavailable.append(item)
    with database() as (db,actor):
        schedules = {k:dict(weekday=w,discovery=d) for k,w,d in db.execute(
            'SELECT id,weekday,discovery FROM weekly WHERE actor=?',(actor,))}
    weekly = {d['draftId']:schedules[d['draftId']] for d in drafts if d['draftId'] in schedules}
    try:
        ai = ollama_client.config()['enabled']
    except ValueError:
        ai = False
    from playlist_dynamic import summaries
    publication = publication_states(owner,actor,drafts)
    _playback_variants(drafts)
    return jsonify(unavailable=unavailable,publication=publication,
                   dynamic=summaries(drafts),aiEnabled=ai,singleProfile=not bool(scope.get('consents')),weekly=weekly,adaptive=True,intentions=[],profiles=profiles,drafts=drafts,
                   localOnly=owner is None,audioEnabled=g.get('access_user',{}).get('role')=='admin',notesEnabled='local' in scope['profileIds'])


@bp.post('/api/playlists/suggestions')
def suggestions():
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    ids = strings(data.get('profileIds'), 12)
    if not ids:
        raise ValueError('Choisis un profil.')
    scope = access()
    if not set(ids) <= set(scope['profileIds']):
        abort(403)
    tracks = for_profiles(ids, local_inventory(indexed=True))
    profiles = source.profiles(ids, scope, tracks, [])
    return jsonify(suggestions=engine.suggestions(profiles, tracks, date.today().year))


@bp.post('/api/playlists/preview')
def preview():
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    options = {k:data[k] for k in ('name','profileIds','count','excluded','pinned','examples','order') if k in data}
    key = secrets.token_hex(16)
    if data.get('draftId'):
        key,rev = reference(data)
        with database() as (db,actor):
            row = db.execute('SELECT body FROM drafts WHERE actor=? AND id=? AND rev=? AND (saved=1 OR created>=?)',
                             (actor,key,rev,int(time.time())-86400)).fetchone()
        if not row:
            abort(409)
        prior,_ = json.loads(row[0])
        if set(strings(options.get('profileIds'),12))!=set(prior['profileIds']):
            abort(409)
        for field in ('_prior','_discovery','filters','zone'):
            if field in prior:
                options[field] = prior[field]
        for field in ('pinned','examples','excluded','count','title','description'):
            if field in prior:
                options.setdefault(field,prior[field])
    if 'filters' in data and not data.get('draftId'):
        filters = data['filters']
        if not isinstance(filters, dict) or set(filters)-playlist_dates.FILTERS:
            abort(400)
        options['filters'] = filters
    edit_presentation(data,options)
    result = calculate(options,local_inventory())
    return store_preview(key,options,result,rev if data.get('draftId') else None)


def store_preview(key,options,result,revision=None,saved_only=False,weekly=None):
    options.setdefault('_selectionYear',date.today().year)
    presentation(options,result)
    now = int(time.time())
    with database() as (db,actor):
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM drafts WHERE actor=? AND saved=0 AND created<?',(actor,now-86400))
        if revision is not None:
            if not db.execute('SELECT 1 FROM drafts WHERE actor=? AND id=? AND rev=? AND saved>=?',
                              (actor,key,revision,int(saved_only))).fetchone():
                abort(409)
        if weekly:
            weekday,discovery,day = weekly
            if db.execute('SELECT 1 FROM drafts WHERE actor=? AND id=? AND saved=0',(actor,key)).fetchone():
                abort(409)
            if not db.execute('''UPDATE weekly SET last_day=? WHERE actor=? AND id=? AND weekday=?
                                 AND discovery=? AND last_day<?''',(day,actor,key,weekday,discovery,day)).rowcount:
                abort(409)
        result.update(draftId=key,revision=secrets.randbits(52)+1)
        db.execute('INSERT OR REPLACE INTO drafts VALUES (?,?,?,0,?,?)',
                   (actor,key,result['revision'],now,json.dumps([options,result])))
    _playback_variants([result])
    return jsonify(result)


@bp.post('/api/playlists/label')
def label():
    data = request.get_json()
    if not isinstance(data, dict):
        abort(400)
    key,rev = reference(data)
    with database() as (db,actor):
        row = db.execute('SELECT body,created FROM drafts WHERE actor=? AND id=? AND rev=? AND (saved=1 OR created>=?)',
                         (actor,key,rev,int(time.time())-86400)).fetchone()
    if not row:
        abort(409)
    options,_ = json.loads(row[0])
    options['_selectionYear'] = selection_year(options,row[1])
    result = checked(row[0],local_inventory(),row[1])
    edit_presentation(data,options)
    return store_preview(key,options,result,rev)


@bp.post('/api/playlists/renew')
def renew():
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    key,rev = reference(data)
    discovery = data.get('discovery',50)
    if type(discovery)!=int or not 0<=discovery<=100:
        abort(400)
    with database() as (db,actor):
        row = db.execute('SELECT body FROM drafts WHERE actor=? AND id=? AND saved=1 AND rev=?',
                         (actor,key,rev)).fetchone()
    if not row:
        abort(409)
    return rotation(key,rev,row[0],discovery)


def rotation(key,rev,body,discovery,weekly=None):
    options,prior = json.loads(body)
    options.pop('_selectionYear',None)
    if options.pop('order',None) is not None:
        options['count'] = len(prior['tracks'])
    options['_prior'] = [{k:t[k] for k in ('fileId','artist','title','recordingId')} for t in prior['tracks']]
    options['_discovery'] = discovery
    result = calculate(options,local_inventory())
    return store_preview(key,options,result,rev,saved_only=True,weekly=weekly)


@bp.post('/api/playlists/weekly')
def weekly():
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    key,rev = reference(data)
    with database() as (db,actor):
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT body FROM drafts WHERE actor=? AND id=? AND rev=? AND saved=1',
                         (actor,key,rev)).fetchone()
        if not row:
            abort(409)
        if json.loads(row[0])[0]['profileIds']!=['local']:
            abort(403)
        if data.get('enabled') is False:
            db.execute('DELETE FROM weekly WHERE actor=? AND id=?',(actor,key))
            return '',204
        if data.get('enabled') is True:
            if db.execute('SELECT 1 FROM rotations WHERE actor=? AND id=?',(actor,key)).fetchone():
                raise ValueError('Désactive la rotation automatique avant de programmer un aperçu.')
            weekday,discovery = data.get('weekday'),data.get('discovery',50)
            if type(weekday)!=int or not 0<=weekday<=6 or type(discovery)!=int or not 0<=discovery<=100:
                abort(400)
            db.execute('INSERT OR REPLACE INTO weekly VALUES (?,?,?,?,?)',
                       (actor,key,weekday,discovery,date.today().toordinal()-1))
            return '',204
        if data.get('check') is not True:
            abort(400)
        plan = db.execute('SELECT weekday,discovery,last_day FROM weekly WHERE actor=? AND id=?',
                          (actor,key)).fetchone()
    if not plan:
        return '',204
    weekday,discovery,last = plan
    today = date.today()
    day = today.toordinal()-(today.weekday()-weekday)%7
    if day<=last:
        return '',204
    return rotation(key,rev,row[0],discovery,(weekday,discovery,day))


@bp.post('/api/playlists/save')
def save():
    data = request.get_json()
    if not isinstance(data,dict):
        abort(400)
    key,rev = reference(data)
    tracks = local_inventory()
    with database() as (db,actor):
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT body,saved,created FROM drafts WHERE actor=? AND id=? AND rev=? AND (saved=1 OR created>=?)',
                         (actor,key,rev,int(time.time())-86400)).fetchone()
        if not row:
            abort(409)
        result = checked(row[0],tracks,row[2])
        if not row[1]:
            db.execute('DELETE FROM rotations WHERE actor=? AND id=?',(actor,key))
            db.execute('DELETE FROM drafts WHERE actor=? AND id=? AND saved=1',(actor,key))
            db.execute('UPDATE drafts SET saved=1 WHERE actor=? AND id=? AND rev=?',(actor,key,rev))
    _playback_variants([result])
    return jsonify(result)


def load_draft(draftId, revision):
    """Read an authorized saved revision. Remote ownership is checked separately."""
    key, rev = reference(dict(draftId=draftId,revision=revision))
    with database() as (db,actor):
        row = db.execute('SELECT rev,body,created FROM drafts WHERE actor=? AND id=? AND saved=1',
                         (actor,key)).fetchone()
        if not row:
            abort(404)
        if row[0]!=rev:
            abort(409)
        try:
            result = checked(row[1],local_inventory(),row[2])
        except PermissionError:
            abort(403)
        except ValueError:
            abort(409)
        if not db.execute('SELECT 1 FROM drafts WHERE actor=? AND id=? AND saved=1 AND rev=?',
                          (actor,key,rev)).fetchone():
            abort(409)
    return {k:result[k] for k in ('name','title','description','profileIds','tracks','warnings')}


# Local listening notes belong to the account. A changed file requires a new approval.
notes_revision = 0
NOTES = {'classic':'Classique du rap','aggressive':'Rap agressif','modern':'Hip-hop moderne',
         'riff':'Riffs de guitare','alternative':'Rock alternatif','groove':'Groove électronique',
         'story':'Texte narratif','family':'Version approuvée pour la famille'}


def local_inventory(*,indexed=False):
    tracks=source.inventory(indexed=True) if indexed else source.inventory()
    import library_ui
    files=library_ui.data['files']
    with database() as (db,actor):
        notes={key:(stamp,json.loads(body)) for key,stamp,body in db.execute(
            'SELECT id,stamp,body FROM notes WHERE actor=?',(actor,))}
    if indexed:
        # Shared rows are read-only. Copy only the rows that need a personal overlay.
        if not notes:
            return tracks
        tracks=list(tracks)
    for i,t in enumerate(tracks):
        if indexed and t['fileId'] not in notes:
            continue
        f=files.get(t['fileId'])
        if not f or not f.get('stamp'):
            continue
        stamp=hashlib.sha256(json.dumps(f['stamp']).encode()).hexdigest()
        if indexed:
            tracks[i]=t=dict(t)
        t['stampKey']=stamp
        previous,labels=notes.get(t['fileId'],('',[]))
        if previous==stamp:
            t['notes']=labels
    return tracks


@bp.post('/api/playlists/notes')
def notes():
    global notes_revision
    if 'local' not in access()['profileIds']:
        abort(403)
    body=request.get_json()
    if not isinstance(body,dict):
        abort(400)
    if 'query' in body:
        q=body['query']
        if not isinstance(q,str) or not 1<=len(q.strip())<=120:
            abort(400)
        terms=q.casefold().split()
        matches=[{k:t.get(k) for k in ('fileId','title','artist','notes','stampKey','energy','bpm')}
                 for t in local_inventory() if t.get('stampKey') and
                 all(term in (t['artist']+' '+t['title']).casefold() for term in terms)]
        return jsonify(labels=NOTES,tracks=matches[:40],total=len(matches))
    labels=strings(body.get('notes'),len(NOTES))
    if not set(labels)<=NOTES.keys():
        abort(400)
    t=next((t for t in local_inventory() if t['fileId']==body.get('fileId')),None)
    if not t or not t.get('stampKey') or t['stampKey']!=body.get('stampKey'):
        abort(409)
    with database() as (db,actor):
        db.execute('INSERT OR REPLACE INTO notes VALUES (?,?,?,?)',
                   (actor,t['fileId'],t['stampKey'],json.dumps(labels)))
    notes_revision += 1
    return jsonify(saved=True)


@bp.post('/api/playlists/zone')
def create_zone():
    import playlist_dynamic as dynamic
    import library_ui
    data=request.get_json()
    if not isinstance(data,dict) or set(data)!={'zone','title'}:
        abort(400)
    options=dict(name=engine.MIX,profileIds=['local'],count=20,zone=data['zone'])
    edit_presentation(data,options)
    if not options['title']:
        abort(400)
    index=library_ui.data['files']
    result=presentation(options,calculate(options,local_inventory()))
    if index is not library_ui.data['files']:
        abort(409)
    if not result['tracks']:
        return jsonify(error='empty'),422
    key,rev=secrets.token_hex(16),secrets.randbits(52)+1
    result.update(draftId=key,revision=rev)
    with database() as (db,actor):
        job=dynamic.configure(dict(days=7,rate=50,count=20,recent=0),key,rev,result,actor)
        db.execute('INSERT INTO drafts VALUES (?,?,?,1,?,?)',
                   (actor,key,rev,int(time.time()),json.dumps([options,result])))
        dynamic.write_job(db,actor,key,job)
    return jsonify(draftId=key,count=len(result['tracks'])),201


@bp.post('/api/playlists/dynamic')
def dynamic():
    from playlist_dynamic import action
    return action()
