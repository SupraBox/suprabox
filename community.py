"""Public metadata only. Cache per source and stable MusicBrainz identifier."""
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import closing, nullcontext
from urllib.parse import urlparse,quote
import module_policy
import requests
from flask import abort,jsonify,request
import pipeline as m
import performance

DAYS=max(1,int(os.environ.get('COMMUNITY_CACHE_DAYS','7')))
lock=threading.Lock()
state=dict(busy=False,done=0,total=0,errors=0,message='',version=0,auto=False)
cache={}
next_call={}
network_lock=threading.Lock()
context=threading.local()
session=requests.Session()
session.headers.update({'User-Agent':'SupraBox/1.4.4-beta.2 (self-hosted music library)'})
cancel=threading.Event()


def database():
    return sqlite3.connect(m.STATE/'community.sqlite')


def init():
    with closing(database()) as db:
        db.execute('CREATE TABLE IF NOT EXISTS stats (id TEXT PRIMARY KEY, updated INTEGER, body TEXT)')
        from personal_access import migrate_discovery
        migrate_discovery(db)
        cache.clear()
        for k,t,body in db.execute("SELECT * FROM stats WHERE id NOT GLOB 'album:*' AND id NOT GLOB 'track:*'"):
            cache[k]=(t,json.loads(body))
    state['auto']=bool(cache.get('auto',(0,False))[1])


def store(key,value):
    store_many({key:value})


def store_many(entries):
    stamp=int(time.time())
    rows=[(key,stamp,json.dumps(value)) for key,value in entries.items()]
    with closing(database()) as db:
        with db:
            db.executemany('INSERT OR REPLACE INTO stats VALUES (?,?,?)',rows)
    cache.update({key:(stamp,value) for key,value in entries.items()})


def available():
    return module_policy.enabled('musicbrainz') or module_policy.enabled('listenbrainz')


def remote(source,url,**kwargs):
    provider={'mb':'musicbrainz','lb':'listenbrainz'}[source]
    method='POST' if 'json' in kwargs else 'GET'
    for attempt in range(3):
        if not module_policy.enabled(provider):
            raise requests.RequestException('Module désactivé')
        with network_lock:
            start=max(next_call.get(source,0),time.monotonic())
            next_call[source]=start+{'mb':1.3,'lb':.55}[source]
        wait=start-time.monotonic()
        if getattr(context,'cancel',cancel).wait(max(0,wait)):
            raise requests.Timeout()
        try:
            with performance.measure('musicbrainz') if source=='mb' else nullcontext():
                if not module_policy.enabled(provider):
                    raise requests.RequestException('Module désactivé')
                response=session.request(method,url,timeout=(7,20),**kwargs)
        except (requests.Timeout,requests.ConnectionError):
            if attempt==2:
                raise
            next_call[source]=time.monotonic()+3*(attempt+1)
            continue
        if response.status_code not in (429,502,503,504):
            break
        retry=response.headers.get('Retry-After','')
        next_call[source]=time.monotonic()+max(3*(attempt+1),min(120,int(retry)) if retry.isdecimal() else 0)
    response.raise_for_status()
    return response.json()


def amazon(release):
    # Physical product ASINs must never be treated as streaming links.
    for rel in release.get('relations',[]):
        if rel.get('ended'):
            continue
        url=urlparse(rel.get('url',{}).get('resource',''))
        if re.fullmatch(r'music\.amazon\.(fr|com|de|it|es|co\.uk|ca|co\.jp|com\.au)',url.hostname or ''):
            match=re.fullmatch(r'/albums/([A-Za-z0-9]{10})/?',url.path)
            if match:
                return 'https://'+url.hostname+'/albums/'+match[1]


def musicbrainz(rid):
    data=remote('mb','https://musicbrainz.org/ws/2/release/'+rid,
                params={'fmt':'json','inc':'release-groups url-rels'})
    return dict(group=data['release-group']['id'],amazon=amazon(data))


def group_id(album,meta):
    groups={f['groupId'] for f in album['files'] if f.get('groupId')}
    if meta and meta.get('group'):
        groups.add(meta['group'])
    return next(iter(groups)) if len(groups)==1 else None


def album_rating(gid):
    data=remote('mb','https://musicbrainz.org/ws/2/release-group/'+gid,
                params={'fmt':'json','inc':'ratings'})
    if data['id']!=gid or 'rating' not in data:
        raise ValueError('Réponse MusicBrainz incomplète')
    rating=data['rating'] or {}
    value=rating.get('value')
    votes=count(rating.get('votes-count')) or 0
    if votes and (type(value) not in (float,int) or not 0<=value<=5):
        raise ValueError('Note MusicBrainz invalide')
    return dict(rating=value if votes else None,votes=votes)


def count(value):
    return int(value) if str(value).isdigit() else None


def listenbrainz(kind,ids):
    field=kind.replace('-','_')+'_mbid'
    rows=remote('lb','https://api.listenbrainz.org/1/popularity/'+kind,json={field+'s':ids})
    found={row[field]:dict(plays=count(row['total_listen_count']),listeners=count(row['total_user_count']))
           for row in rows}
    return {i:found[i] for i in ids}


def identifiers(album):
    ids={f['release'] for f in album['files'] if f.get('release')}
    recordings=sorted({f['recording'] for f in album['files'] if f.get('recording')})
    return (next(iter(ids)) if len(ids)==1 else None),recordings


def get(key):
    return cache.get(key,(0,None))[1]


def details(album,full=False):
    rid,recs=identifiers(album)
    mb=module_policy.enabled('musicbrainz')
    lb=module_policy.enabled('listenbrainz')
    meta=get('mb:'+rid) if rid and mb else None
    group=group_id(album,meta)
    rating=get('rating:'+group) if group and mb else None
    if mb and group and rating is None:
        # A previous release lookup or a synced discography may already contain the score.
        if meta and meta.get('votes'):
            rating=meta
        else:
            for aid in {f.get('artistId') for f in album['files'] if f.get('artistId')}:
                cached=(get('disc:'+aid) or {}).get(group)
                if cached and cached.get('votes'):
                    rating=cached
                    break
    stats=dict(group=group,amazon=(meta or {}).get('amazon'),rating=(rating or {}).get('rating'),
               votes=(rating or {}).get('votes',0),ratingChecked=rating is not None)
    stats.update(identified=bool(rid or group),lb=get('group:'+group) if group and lb else None)
    if full:
        stats['updated']=cache.get('rating:'+group,(0,))[0] if group and mb else None
        stats['tracks']={i:dict(lb=get('rec:'+i) if lb else None) for i in recs}
        stats['search']='https://music.amazon.fr/search/'+quote(album['artist']+' '+album['album'],safe='')
    return stats


def update(album,force,failures):
    rid,recs=identifiers(album)
    def due(key):
        return force or time.time()-cache.get(key,(0,None))[0]>=86400*DAYS
    def load(provider,prefix,ids,fn):
        if not module_policy.enabled(provider.lower()):
            return
        pending=[i for i in ids if due(prefix+i)]
        if not pending or failures.get(provider,0)>=3 or cancel.is_set():
            return
        try:
            rows=fn(pending)
            for i in pending:
                store(prefix+i,rows[i])
            failures[provider]=0
        except (requests.RequestException,ValueError,TypeError,KeyError,AttributeError):
            # Do not log request URLs or overwrite previous successes.
            failures[provider]=failures.get(provider,0)+1
            state['errors']+=1
            state['failed']=sorted(set(state.get('failed',[]))|{provider})
    if rid:
        load('MusicBrainz','mb:',[rid],lambda ids:{rid:musicbrainz(rid)})
    group=group_id(album,get('mb:'+rid) if rid else None)
    if group:
        load('MusicBrainz','rating:',[group],lambda ids:{group:album_rating(group)})
        load('ListenBrainz','group:',[group],lambda ids:listenbrainz('release-group',ids))
    for pos in range(0,len(recs),50):
        load('ListenBrainz','rec:',recs[pos:pos+50],lambda ids:listenbrainz('recording',ids))


def worker(albums,force):
    failures={}
    try:
        for i,a in enumerate(albums):
            if cancel.is_set() or not available():
                break
            state['message']=a['artist']+' · '+a['album']
            update(a,force,failures)
            state['done']=i+1
        state['message']='Interrompu' if cancel.is_set() else 'Vérification terminée'
        if state['errors']:
            state['message']+=' · réponses incomplètes · '+', '.join(state['failed'])
    except Exception:
        state['message']='Erreur de synchronisation. Vérifie le stockage dans /state.'
        state['errors']+=1
    finally:
        state.update(busy=False,version=state['version']+1)


def start(albums,force=False):
    with lock:
        if state['busy'] or not albums or not available():
            return False
        cancel.clear()
        state.update(busy=True,done=0,total=len(albums),message='',errors=0,failed=[])
        threading.Thread(target=worker,args=(albums,force),daemon=True).start()
        return True


def schedule():
    import library_ui
    while True:
        if state['auto'] and available() and not state['busy'] and not library_ui.state['busy']:
            start(list(library_ui.albums.values()))
        time.sleep(3600)


def status():
    return dict(state,days=DAYS)


def action(albums):
    data=request.get_json()
    if not isinstance(data,dict):
        abort(400)
    if data.get('action')=='auto' and isinstance(data.get('enabled'),bool):
        store('auto',data['enabled'])
        state['auto']=data['enabled']
    elif data.get('action')=='stop':
        cancel.set()
    elif data.get('action')=='refresh':
        ident=data.get('id')
        if ident is not None and (not isinstance(ident,str) or ident not in albums):
            abort(404)
        if not start([albums[ident]] if ident else list(albums.values()),bool(ident)):
            abort(409)
    else:
        abort(400)
    return jsonify(status()),202
