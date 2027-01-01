"""Weekly charts and artist discographies. Never send local paths or audio."""
from datetime import date,timedelta
from collections import defaultdict
import re
import threading
import time
from urllib.parse import quote
from flask import Blueprint,abort,current_app,jsonify,request
import module_policy
import requests
import catalog
import community as c
import library_ui as lib
import weekly_charts as charts
import personal as ps

bp=Blueprint('discovery',__name__)
guard=threading.Lock()
stop=threading.Event()
state=dict(busy=False,done=0,total=0,message='',errors=[],version=0)
VARIOUS='89ad4ac3-39f7-470e-963a-56509c546377'


def profiles():
    return ps.profiles() if module_policy.enabled('jellyfin') else {'local':'Bibliothèque'}


def current_profile():
    if request.args.get('profile','local')!='local' and not module_policy.enabled('jellyfin'):
        abort(404)
    return ps.current()


def artists():
    return {f['artistId']:f['artist'] for f in lib.data['files'].values()
            if f.get('artistId') and f['artistId']!=VARIOUS}


def age(key):
    return time.time()-c.cache.get(key,(0,None))[0]


def interrupted():
    return stop.is_set() or not module_policy.enabled('discovery')


def pages(endpoint,params,field,count):
    offset=0
    while True:
        if interrupted():
            raise InterruptedError()
        data=c.remote('mb','https://musicbrainz.org/ws/2/'+endpoint,
                      params=dict(params,fmt='json',limit=100,offset=offset))
        rows=data[field]
        yield from rows
        offset+=len(rows)
        if offset>=data[count]:
            break
        if not rows:
            raise ValueError('Pagination MusicBrainz incomplète')


def discography(aid):
    params={'artist':aid,'type':'album|ep|single','release-group-status':'website-default',
            'inc':'ratings artist-credits url-rels'}
    result={}
    for g in pages('release-group',params,'release-groups','release-group-count'):
        if not any(x['artist']['id']==aid for x in g.get('artist-credit',[])):
            continue
        secondary=g.get('secondary-types') or []
        kind=next((k for k in ('Live','Compilation','Remix','Soundtrack','DJ-mix') if k in secondary),
                  'Autre' if secondary else g.get('primary-type'))
        rating=g.get('rating') or {}
        result[g['id']]=dict(gid=g['id'],title=g['title'],kind=kind,date=g.get('first-release-date') or '',
                             rating=rating.get('value'),votes=rating.get('votes-count',0),amazon=c.amazon(g),
                             note=g.get('disambiguation',''))
    return result


def reissues(aid,groups):
    today=date.today()
    query=f'arid:{aid} AND date:[{today-timedelta(days=90)} TO {today+timedelta(days=365)}] AND status:official AND primarytype:album'
    dated={}
    for rel in pages('release',{'query':query},'releases','count'):
        gid=rel.get('release-group',{}).get('id')
        original=groups.get(gid)
        when=rel.get('date','')
        if not original or not original['date'] or len(when)!=10:
            continue
        # Avoid flagging ordinary simultaneous regional editions.
        first=original['date']
        if len(first)<10:
            first+='-12-31' if len(first)==4 else '-28'
        if (date.fromisoformat(when)-date.fromisoformat(first)).days<90:
            continue
        if gid not in dated or dated[gid]['date']<when:
            dated[gid]=dict(original,date=when,kind='Réédition',rid=rel['id'],note=rel.get('disambiguation',''))
    return list(dated.values())


def soundalikes(aid):
    raw=c.remote('lb','https://api.listenbrainz.org/1/lb-radio/artist/'+aid,
                 params=dict(mode='easy',max_similar_artists=12,max_recordings_per_artist=2,pop_begin=0,pop_end=100))
    return [items[0]['similar_artist_name'] for k,items in raw.items() if k!=aid and items]


def update_artist(aid,force):
    if interrupted() or not module_policy.enabled('musicbrainz'):
        return
    key='disc:'+aid
    if force or age(key)>86400*6:
        c.store(key,discography(aid))
    groups=c.get(key)
    def optional(label,prefix,load):
        if interrupted() or (not force and age(prefix+aid)<86400*6):
            return
        try:
            c.store(prefix+aid,load())
        except (ValueError,TypeError,KeyError,requests.RequestException):
            warn(label)
    def origin():
        data=c.remote('mb','https://musicbrainz.org/ws/2/artist/'+aid,
                      params={'fmt':'json'},allow_redirects=False)
        if data.get('id')!=aid:
            raise ValueError('Artiste invalide')
        return data.get('country') or 'unknown'
    if force or age('artist-country:'+aid)>90*86400:
        optional('MusicBrainz','artist-country:',origin)
    optional('Rééditions','editions:',lambda:reissues(aid,groups))
    if not module_policy.enabled('listenbrainz'):
        return
    optional('Artistes similaires','similar:',lambda:soundalikes(aid))
    def popularity():
        ids=[gid for gid,g in groups.items() if g['kind']=='Album']
        out={}
        for i in range(0,len(ids),50):
            if interrupted():
                raise InterruptedError()
            out.update(c.listenbrainz('release-group',ids[i:i+50]))
        return out
    optional('Écoutes','popular:',popularity)


def warn(label):
    if label not in state['errors']:
        state['errors']=[*state['errors'],label]


def artwork_key(row):
    return 'chart-art:'+catalog.key(catalog.norm(row['artist'])+'\n'+catalog.norm(row['title']))


def find_artwork(row):
    def phrase(text):
        return '"'+text.replace('\\','\\\\').replace('"','\\"')+'"'
    query='artist:'+phrase(row['artist'])+' AND releasegroup:'+phrase(row['title'])
    data=c.remote('mb','https://musicbrainz.org/ws/2/release-group/',
                  params=dict(query=query,limit=25,fmt='json'))
    hits=set()
    for group in data['release-groups']:
        if group.get('primary-type') not in ('Album','EP'):
            continue
        artist=''.join(x['name']+x.get('joinphrase','') for x in group['artist-credit'])
        if (catalog.norm(artist)==catalog.norm(row['artist']) and
                catalog.norm(group['title'])==catalog.norm(row['title'])):
            hits.add(group['id'])
    if len(hits)==1 and data.get('count',0)<=25:
        return hits.pop()


def search_artwork(rows):
    state.update(total=len(rows),message='Recherche de pochettes')
    failures=0
    for i,row in enumerate(rows):
        if interrupted() or not module_policy.enabled('musicbrainz'):
            break
        try:
            c.store(artwork_key(row),find_artwork(row) or '')
            failures=0
        except (requests.RequestException,KeyError,ValueError,TypeError):
            if interrupted():
                break
            warn('MusicBrainz')
            failures+=1
            if failures>=3:
                break
        state.update(done=i+1)


def worker(mode,aid):
    c.context.cancel=stop
    try:
        if interrupted():
            return
        if mode=='chart':
            state['message']='Classements hebdomadaires'
            c.store('weekly-attempt',True)
            charts.refresh(warn)
            if not interrupted() and not state['errors']:
                c.store('weekly-run',True)
        if mode=='artwork':
            search_artwork(aid)
        elif mode!='chart':
            names=artists()
            targets=[aid] if aid else sorted(names,key=lambda k: -age('disc:'+k))
            state['total']=len(targets)
            consecutive=0
            for i,key in enumerate(targets):
                if interrupted() or not module_policy.enabled('musicbrainz'):
                    break
                state.update(done=i,message=names.get(key,''))
                try:
                    update_artist(key,bool(aid))
                    consecutive=0
                except InterruptedError:
                    break
                except Exception:
                    warn('MusicBrainz')
                    consecutive+=1
                    if consecutive>=3:
                        break
                state.update(done=i+1)
    finally:
        state.update(message='Interrompu' if interrupted() else 'Actualisation terminée',
                     version=state['version']+1,busy=False)


def start(mode,aid=None):
    with guard:
        if not module_policy.enabled('discovery') or state['busy'] or (mode in ('artists','artwork') and not module_policy.enabled('musicbrainz')):
            return False
        state.update(busy=True,done=0,total=0,message='Connexion…',errors=[])
        stop.clear()
        threading.Thread(target=worker,args=(mode,aid),daemon=True).start()
        return True


def scheduled_check():
    if not module_policy.enabled('discovery') or state['busy']:
        return
    week=7*86400
    if (c.get('settings-v1') or {}).get('CHARTS_ENABLED',True) and age('weekly-run')>=week and age('weekly-attempt')>=3600:
        start('chart')
    elif module_policy.enabled('musicbrainz') and c.get('discovery-auto') and age('discovery-run')>=week:
        if start('artists'):
            c.store('discovery-run',True)


def schedule():
    while True:
        scheduled_check()
        time.sleep(300)


def title_key(s):
    return catalog.comparable(re.sub(r'\s*[([](?:explicit|deluxe(?: edition)?|e|édition deluxe)[])]$','',s,flags=re.I))


mark_lock=threading.Lock()


def imported(files):
    """Retire only pending album bookmarks after a verified shared publication."""
    marks=set()
    groups=set()
    for f in files:
        artist=catalog.comparable(f['artist'])
        title=title_key(f['album'])
        if artist and title:
            marks.add(catalog.key(artist+'/'+title))
        if f.get('groupId'):
            groups.add(f['groupId'])
    with mark_lock:
        changes={}
        for key,(_,value) in c.cache.copy().items():
            if value!='later' or not key.startswith('account:') or ':mark:' not in key:
                continue
            prefix,mark=key.rsplit(':mark:',1)
            ref=prefix+':pendingGroup:'+mark
            group=c.get(ref)
            if (group in groups if group and groups else mark in marks):
                changes[key]=None
                if group:
                    changes[ref]=None
        if changes:
            c.store_many(changes)


def cached_artwork():
    """Only reuse unambiguous groups for display, never to change a match."""
    groups=defaultdict(set)
    for aid,artist in artists().items():
        name=catalog.comparable(artist)
        for group in (c.get('disc:'+aid) or {}).values():
            if group.get('kind') in ('Album','Compilation','Live','EP'):
                groups[name,catalog.comparable(group['title'])].add(group['gid'])
    if module_policy.enabled('listenbrainz'):
        weeks=sorted(k for k in c.cache.copy() if k.startswith('weekly:listenbrainz:'))
        for week in weeks[-12:]:
            for row in (c.get(week) or {}).get('albums',[]):
                if row.get('gid'):
                    groups[catalog.comparable(row['artist']),catalog.comparable(row['title'])].add(row['gid'])
    return {key:next(iter(ids)) for key,ids in groups.items() if all(key) and len(ids)==1}


def inventory():
    uid=current_profile()
    prefix=ps.prefix(uid)
    score=ps.scorer(uid,(c.get(prefix+"level") if c.get(prefix+"level") is not None else 50)/100)
    names=defaultdict(set)
    titles=defaultdict(set)
    owned=defaultdict(set)
    albums=lib.albums
    for local,a in albums.items():
        for f in a['files']:
            name=catalog.comparable(f['artist'])
            names[name].add(local)
            titles[name,title_key(f['album'])].add(local)
            group=f.get('groupId') or (c.get('mb:'+f['release']) or {}).get('group')
            if group:
                owned[group].add(local)
    mb=module_policy.enabled('musicbrainz')
    similar={}
    for aid,artist in (artists().items() if module_policy.enabled('listenbrainz') else []):
        for other in c.get('similar:'+aid) or []:
            similar.setdefault(catalog.comparable(other),artist)
    art=None
    def enrich(row):
        nonlocal art
        if not mb and row.get('cover','') and row['cover'].startswith('https://coverartarchive.org/'):
            row=dict(row,cover=None)
        artist=row['artist']
        name=catalog.comparable(artist)
        key=title_key(row['title'])
        gid=row.get('gid')
        matches=owned.get(gid) or titles.get((name,key),set())
        # A chart without artwork must not erase a local or cached sleeve.
        if len(matches)==1 and (not gid or gid in owned):
            cover=albums[next(iter(matches))].get('cover')
            if cover:
                fallback=row.get('cover') or ''
                row=dict(row,cover='/collection/cover/'+cover)
                if fallback.startswith('/discover/art/'):
                    row['fallbackCover']=fallback
        if mb and not row.get('cover') and not gid:
            if art is None:
                art=cached_artwork()
            candidate=c.get(artwork_key(row)) or art.get((name,catalog.comparable(row['title'])))
            if candidate and re.fullmatch(r'[0-9a-fA-F-]{36}',candidate):
                row=dict(row,cover='https://coverartarchive.org/release-group/'+candidate+'/front-250')
        status='exact' if gid in owned else 'probable' if matches else 'missing'
        locals_=[dict(id=k,formats=albums[k]['formats']) for k in sorted(matches)]
        amazon=row.get('amazon')
        if not amazon and len(matches)==1:
            amazon=c.details(albums[next(iter(matches))]).get('amazon')
        bookmark=catalog.key(name+'/'+key)
        return score(dict(row,local=locals_,match=status,known=len(names.get(name,[])),similar=similar.get(name),
                    mark=bookmark,pref=c.get(prefix+'mark:'+bookmark),ignore=c.get(prefix+'ignore:'+name),artistKey=name,
                    amazon=amazon,search='https://music.amazon.fr/search/'+quote(artist+' '+row['title'],safe='')))
    return enrich


@bp.get('/discovery')
def page():
    return current_app.send_static_file('discovery.html')


@bp.get('/discover/state')
def status():
    names=artists()
    sources=charts.sources()
    weeks=sources[0]['weeks'] if sources else []
    return jsonify(**state,sources=sources,weeks=weeks,artists=names,auto=bool(c.get('discovery-auto')),
                   indexed=sum('disc:'+aid in c.cache for aid in names),
                   unidentified=len({f['artist'] for f in lib.data['files'].values() if not f.get('artistId')}),
                   revision=lib.state['revision'])


@bp.get('/discover/list')
def listing():
    enrich=inventory()
    if 'week' in request.args:
        week=request.args['week']
        if not re.fullmatch(r'\d{4}-\d{2}',week):
            abort(400)
        selected=request.args.get('source')
        for source in charts.sources():
            if week in source['weeks'] and selected in (None,source['id']):
                return jsonify([enrich(row) for row in charts.listing(source,week)])
        return jsonify([])
    return jsonify(records(enrich,request.args.get('artist')))


def records(enrich,selected=None):
    if not module_policy.enabled('musicbrainz'):
        return []
    listen=module_policy.enabled('listenbrainz')
    names=artists()
    out={}
    for aid,artist in names.items():
        if selected and selected!=aid:
            continue
        pop=(c.get('popular:'+aid) or {}) if listen else {}
        for g in [*(c.get('disc:'+aid) or {}).values(),*(c.get('editions:'+aid) or [])]:
            gid=g['gid']
            rid=g.get('rid')
            group=rid or gid
            if group in out:
                continue
            row=enrich(dict(g,artist=artist,artistCountry=c.get('artist-country:'+aid),plays=pop.get(gid,{}).get('plays'),
                       cover='https://coverartarchive.org/release-group/'+gid+'/front-250'))
            out[group]=row
    return list(out.values())


@bp.post('/discover')
def action():
    data=request.get_json()
    if not isinstance(data,dict):
        abort(400)
    prefix=ps.prefix(current_profile())
    act=data.get('action')
    if act in ('artists','auto','artwork') and not module_policy.enabled('musicbrainz'):
        abort(404)
    if act=='level' and type(data.get('value')) is int and 0<=data['value']<=100:
        c.store(prefix+'level',data['value'])
    elif act=='stop':
        stop.set()
    elif act=='auto' and isinstance(data.get('enabled'),bool):
        c.store('discovery-auto',data['enabled'])
    elif act=='artwork':
        week=data.get('week')
        source=next((x for x in charts.sources() if x['id']==data.get('source') and week in x['weeks']),None)
        if not source or source['id']=='archive':
            abort(400)
        enrich=inventory()
        todo={artwork_key(row):row for row in charts.listing(source,week)
              if not enrich(row).get('cover') and age(artwork_key(row))>7*86400}
        if not start(act,list(todo.values())):
            abort(409)
    elif act in ('chart','artists'):
        aid=data.get('artist')
        if aid is not None and (not isinstance(aid,str) or aid not in artists()):
            abort(400)
        if not start(act,aid):
            abort(409)
    elif act=='mark' and isinstance(data.get('key'),str) and re.fullmatch('[a-f0-9]{32}',data['key']) and data.get('value') in ('later','ignored','favorite',None):
        group=data.get('gid')
        if group is not None and (not isinstance(group,str) or not re.fullmatch('[a-fA-F0-9-]{36}',group)):
            abort(400)
        with mark_lock:
            changes={prefix+'mark:'+data['key']:data.get('value')}
            ref=prefix+'pendingGroup:'+data['key']
            if group or c.get(ref):
                changes[ref]=group if data.get('value')=='later' else None
            c.store_many(changes)
    elif act=='ignore' and isinstance(data.get('key'),str) and 0<len(data['key'])<=500 and isinstance(data.get('enabled'),bool):
        c.store(prefix+'ignore:'+data['key'],data['enabled'])
    else:
        abort(400)
    return '',202


@bp.post('/discover/sync')
def sync():
    if not module_policy.enabled('jellyfin'):
        abort(404)
    return ps.sync()


@bp.get('/discover/home')
def home():
    uid=current_profile()
    prefix=ps.prefix(uid)
    stats=ps.stats(uid)
    enrich=inventory()
    groups=records(enrich)
    if request.args.get('summary')=='1':
        today=date.today()
        start=str(today-timedelta(days=90))
        candidates=(r for r in groups if r['affinity'] and not r['local'] and
                    r.get('kind','Album')=='Album' and start<=r.get('date','')<=str(today))
        releases={}
        for r in sorted(candidates,key=lambda r:(r['affinity'],r['date']),reverse=True):
            releases.setdefault(r['mark'],r)
            if len(releases)==6:
                break
        listens=sorted(((a,n) for a,n in stats.get('listens',{}).items() if n>0),
                       key=lambda pair:pair[1],reverse=True)
        return jsonify(profiles=profiles(),updated=stats.get('updated'),recent=stats.get('recent',[])[:5],
                       artists=listens[:5],releases=list(releases.values()))
    sources=charts.sources()
    current=[x for x in sources if x['id']!='archive']
    chart=[enrich(r) for source in current for r in charts.listing(source,source['weeks'][0])]
    owned=[]
    for a in lib.albums.values():
        if a.get('cover'):
            owned.append(enrich(dict(artist=a['artist'],title=a['album'],cover='/collection/cover/'+a['cover'])))
    allrows={r['mark']:r for r in [*owned,*groups,*chart]}
    # Older chart entries can remain in the personal shortlist.
    history=((s['id'],w) for s in charts.sources(include_hidden=True) for w in s['weeks']
             if s not in current or w!=s['weeks'][0])
    for source,week in history:
        for raw in charts.snapshot(source,week):
            mark=catalog.key(catalog.comparable(raw['artist'])+'/'+title_key(raw['title']))
            if mark not in allrows and c.get(prefix+'mark:'+mark):
                allrows[mark]=enrich(raw)
    today=date.today()
    friday=ps.friday(today)
    def ranked(rows,key=lambda r:r['affinity'],limit=18):
        unique={}
        for r in sorted(rows,key=key,reverse=True):
            if r['affinity']:
                unique.setdefault(r['mark'],r)
        return list(unique.values())[:limit]
    missing=[r for r in allrows.values() if not r['local'] and r.get('kind','Album')=='Album'
             and r.get('date','')<=str(today) and r['affinity']]
    seed=uid+str(friday)
    def lottery(r):
        return r['affinity'] + int(catalog.key(seed+r['mark'])[:6],16)%38
    top={catalog.comparable(name) for name,_ in stats.get('artists',[])[:12]}
    absent={}
    known={catalog.comparable(a['artist']) for a in lib.albums.values()}
    for aid,artist in (artists().items() if module_policy.enabled('listenbrainz') else []):
        for other in c.get('similar:'+aid) or []:
            key=catalog.comparable(other)
            if key not in known and not c.get(prefix+'ignore:'+key):
                absent.setdefault(key,dict(name=other,via=artist))
    return jsonify(profiles=profiles(),level=c.get(prefix+'level'),friday=str(friday),
        stats={k:v for k,v in stats.items() if k not in ('albums','styles')},
        similar=sorted(absent.values(),key=lambda x:catalog.comparable(x['via']) not in top)[:30],
        shelves=dict(
            friday=ranked(missing,lottery,10),
            french=ranked([r for r in groups if r.get('artistCountry')=='FR' and r.get('kind')=='Album'
                           and not r['local'] and r.get('date','')<=str(today)],lambda r:r.get('date','')),
            new=ranked([r for r in groups if str(today-timedelta(days=90))<=r.get('date','')<=str(today)],lambda r:r['date']),
            gems=ranked([r for r in missing if 0<(r.get('plays') or 0)<10000 and (r.get('rating') or 0)>=3.5]),
            rise=ranked([r for r in chart if (r.get('previous') or 0)-r['rank']>=5],lambda r:r['previous']-r['rank']),
            because=ranked([r for r in missing if catalog.comparable(r.get('similar') or r['artist']) in top]),
            classics=ranked([r for r in missing if (r.get('rating') or 0)>=4 and (r.get('votes') or 0)>=5],lambda r:r['votes']),
            saved=ranked([r for r in allrows.values() if r['pref'] in ('later','favorite') or r['favorite']],limit=None),
            forgotten=ranked([r for r in owned if r['last'] and r['last'][:10]<str(today-timedelta(days=180))],lambda r:-int(r['last'][:4])),
            ignored=[r for r in allrows.values() if not r['affinity']]))
