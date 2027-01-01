"""Private Jellyfin playlists. One SupraBox worker, explicit consent for each manual transfer."""
from collections import defaultdict, deque, OrderedDict
from hashlib import sha256
import json
import os
import re
import secrets
import tempfile
import threading
import time
from urllib.parse import urlsplit

from flask import Blueprint, current_app, request, jsonify
import requests
from werkzeug.exceptions import HTTPException

import performance
import module_policy
import jelly_config
import personal_access as privacy
import jellyfin_playlists as planner
import library_ui
import pipeline as m

bp = Blueprint('playlist_sync', __name__, url_prefix='/api/playlists/jellyfin')
lock = threading.RLock()
plans = OrderedDict()
CAPS = {'private', 'read-back', 'owner-session'}


class Blocked(Exception):
    pass


def require(ok, code):
    if not ok:
        raise Blocked(code)


def fingerprint(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


class Transport:
    """Credentials come exclusively from a trusted owner session adapter."""
    def __init__(self, cfg, session):
        self.url = cfg['url'].rstrip('/')
        parsed = urlsplit(self.url)
        require((parsed.scheme == 'https' or jelly_config.docker_endpoint(self.url)) and parsed.hostname and parsed.username is None
                and not parsed.query and not parsed.fragment, 'insecure-server')
        token = session['token']
        require(self.url == session['url'] and token != cfg['key']
                and re.fullmatch('[a-zA-Z0-9._-]{1,256}', token), 'owner-session')
        self.headers = jelly_config.headers({'key': token})
        self.device = session.get('deviceId')
        if session.get('deviceId'):
            device = session['deviceId']
            require(re.fullmatch(r'[a-zA-Z0-9._-]{1,128}', device), 'owner-session')
            self.headers['Authorization'] = self.headers['Authorization'].replace(
                'DeviceId="suprabox"', f'DeviceId="{device}"', 1)
        self.writable = session.get('privateVerified') is True
        self.identity = fingerprint([token, session['serverId'], session['version']])
        info = self.get('/System/Info/Public')
        require(info['Id'] == session['serverId'] and info['Version'] == session['version'], 'unsupported')
        self.server_id,self.version=info['Id'],info['Version']
        self.server = fingerprint([self.url, info['Id']])
        self.actor = planner.uid(self.get('/Users/Me')['Id'])
        require(self.actor in cfg['users'] and self.actor==session.get('actor',self.actor), 'owner-session')
        self.allowed = set(cfg['users'])

    def call(self, method, path, **kwargs):
        require(method=='GET' or self.writable, 'unsupported')
        try:
            with performance.measure('jellyfin'), requests.Session() as client:
                client.trust_env = False
                require(jelly_config.enabled(), 'jellyfin-disabled')
                response = client.request(method, self.url+path, headers=self.headers,
                                          timeout=(4, 20), allow_redirects=False, **kwargs)
                require(response.status_code not in (429,500,502,503,504),'remote-unavailable')
                require(response.status_code in ((200,) if method=='GET' else (200,201,204)),
                        'remote-refused')
                return response.json() if response.content else {}
        except (requests.RequestException, ValueError):
            raise Blocked('remote-unavailable') from None

    def get(self, path, **params):
        return self.call('GET', path, params=params)

    def send(self, proposed, target, *, authorize=None):
        require(planner.uid(self.get('/Users/Me')['Id']) == self.actor, 'wrong-owner')
        if authorize is not None:
            authorize()
        body = dict(Name=proposed['name'], Ids=proposed['ids'], IsPublic=False, Users=[])
        if target:
            self.call('POST', '/Playlists/'+planner.uid(target), json=body)
            return target
        body.update(UserId=self.actor, MediaType='Audio')
        return planner.uid(self.call('POST', '/Playlists', json=body)['Id'])


def storage(account=None):
    account = account or privacy.account()
    # Existing bindings, grants and backups are exclusively the initial account's.
    name = 'playlist-sync.json' if account==privacy.INITIAL else 'playlist-sync-'+account+'.json'
    return m.STATE/name


def load(account=None):
    try:
        return json.loads(storage(account).read_text())
    except FileNotFoundError:
        return dict(grants={}, links={}, schedules={})


def save(state, account=None):
    path = storage(account)
    with tempfile.NamedTemporaryFile(mode='w', dir=m.STATE, delete=False) as handle:
        try:
            json.dump(state, handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(handle.name, path)
            fd = os.open(m.STATE, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            m.Path(handle.name).unlink(missing_ok=True)


def draft_for(body):
    from playlist_ui import load_draft
    draft = load_draft(body['draftId'], body['revision'])
    require(isinstance(draft, dict) and isinstance(draft.get('profileIds'),list)
            and draft['profileIds'] and isinstance(draft.get('tracks'),list) and draft['tracks']
            and draft.get('revision',body['revision'])==body['revision']
            and draft.get('draftId',body['draftId'])==body['draftId'],
            'draft-unavailable')
    return draft


def binding(api, body):
    owner = planner.uid(body['owner'])
    require(owner in api.allowed, 'unknown-owner')
    return fingerprint([api.server, owner, body['draftId']])


def consent_key(key, body, draft):
    scope = [key, body['revision'], draft['profileIds'], draft['name'],
             [t['fileId'] for t in draft['tracks']]]
    # Preserve existing grants for default names only.
    if draft.get('title',draft['name'])!=draft['name']:
        scope.append(draft['title'])
    return fingerprint(scope)


def permitted(db, scope, profiles, api):
    grants = db['grants'].get(scope, {})
    return all(p in api.allowed | {'local'} and grants.get(p, 0) > time.time() for p in profiles)


def delta(old, new):
    positions = defaultdict(deque)
    for i, item in enumerate(old, 1):
        positions[item].append(i)
    changes = []
    for i, item in enumerate(new, 1):
        previous = positions[item].popleft() if positions[item] else None
        if previous != i:
            changes.append(dict(kind='move' if previous else 'add', itemId=item,
                                source=previous, destination=i))
    changes.extend(sorted((dict(kind='remove', itemId=k, source=i, destination=None)
                           for k, queue in positions.items() for i in queue), key=lambda x:x['source']))
    return changes


def read_target(api, target):
    playlists = planner.index(api.get, api.actor, 'Playlist')
    require(target in playlists, 'missing-playlist')
    return planner.snapshot(api.get, api.actor, target, playlists[target]['Name'])


def reconcile(db, link, api, account=None):
    pending = link['pending']
    target = pending.get('target')
    # A name collision is never proof of ownership after a lost creation response.
    require(target, 'creation-uncertain')
    actual = read_target(api, target)
    expected = pending['proposed']
    require(actual['ids']==expected['ids'] and actual['name']==expected['name'],
            'remote-change')
    link.update(baseline=actual, scope=pending['scope'], profiles=pending['profiles'])
    del link['pending']
    save(db, account)


def recover_creation(link, api, scope):
    """Offer explicit local reattachment only after verifying ownership and content."""
    pending = link['pending']
    require(not pending.get('target') and pending['scope']==scope, 'creation-uncertain')
    expected = pending['proposed']
    matches = [k for k,v in planner.index(api.get, api.actor, 'Playlist').items()
               if v['Name']==expected['name']]
    require(len(matches)==1, 'creation-uncertain')
    actual = read_target(api,matches[0])
    require(actual['ids']==expected['ids'], 'remote-change')
    return dict(action='reconcile', before=actual, proposed=expected, reviewRequired=True)


def simulate(db, api, body):
    key = binding(api, body)
    require(planner.uid(body['owner']) == api.actor, 'wrong-owner')
    draft = draft_for(body)
    scope = consent_key(key, body, draft)
    # One explicit click covers only this personal snapshot. It never grants
    # scheduled access or consent on behalf of another profile.
    once = body.get('personalOnce') is True
    def allowed(scope, profiles):
        if once:
            return profiles in ([api.actor], ['local'])
        return permitted(db, scope, profiles, api)
    require(allowed(scope, draft['profileIds']), 'consent-required')
    link = db['links'].get(key, {})
    if body.get('recover'):
        require('pending' in link, 'no-pending')
        return dict(plan=recover_creation(link,api,scope), key=key, scope=scope,
                    profiles=draft['profileIds'], draft=fingerprint(draft), canRestore=False,
                    identity=api.identity)
    if 'pending' in link:
        reconcile(db, link, api)
    restore = None
    profiles = draft['profileIds']
    if body.get('restore'):
        backup = link.get('backup')
        require(backup, 'no-backup')
        scope, profiles = backup['scope'], backup['profiles']
        require(allowed(scope, profiles), 'consent-required')
        restore = backup['snapshot']
    plan = planner.preview(draft, get=api.get, files=library_ui.data['files'],
        root=os.getenv('JELLYFIN_MUSIC_PATH','/data/music'), owner=api.actor, actor=api.actor,
        allowed=api.allowed, consents={api.actor:draft['profileIds']}, capabilities=CAPS,
        baseline=link.get('baseline'), restore=restore)
    return dict(plan=plan, key=key, scope=scope, profiles=profiles, draft=fingerprint(draft),
                identity=api.identity, canRestore=bool(link.get('backup')))


def review(result, body):
    plan = result['plan']
    matches = plan.get('matches', [])
    old = plan.get('before') or {}
    proposed = plan.get('proposed') or {}
    blocked = plan['action']=='blocked'
    token = secrets.token_hex(24)
    if plan.get('reviewRequired'):
        plans[privacy.account(),token] = (time.time()+600, body, fingerprint(result))
        while len(plans)>128:
            plans.popitem(last=False)
    return dict(simulationId=token, action=plan['action'], canApply=bool(plan.get('reviewRequired')),
                canRestore=result['canRestore'], matches=matches, name=proposed.get('name'),
                previousName=old.get('name'), playlistId=old.get('playlist'),
                warnings=plan.get('warnings',0),
                differences=[] if blocked else delta(old.get('ids',[]), proposed['ids']),
                exclusions=[i for i,x in enumerate(matches) if x not in ('matched','ambiguous')],
                ambiguities=[i for i,x in enumerate(matches) if x=='ambiguous'],
                blockers=[plan['reason']] if blocked else [])


def commit(db, api, body):
    require(not current_app.config.get('READ_ONLY'), 'read-only')
    require(body.get('confirm') is True, 'confirmation-required')
    token = body['simulationId']
    entry = plans.get((privacy.account(),token))
    require(entry and entry[0]>time.time(), 'expired')
    _, spec, expected = entry
    require(all(body.get(k,v)==v for k,v in spec.items()), 'changed-request')
    result = simulate(db, api, spec)
    require(fingerprint(result)==expected, 'stale-preview')
    del plans[privacy.account(),token]
    plan = result['plan']
    link = db['links'].setdefault(result['key'], {})
    before = plan['before']
    target = before and before['playlist']
    if plan['action']=='reconcile':
        link['pending']['target'] = target
        reconcile(db,link,api)
        return dict(action='reconcile',verified=True,canRestore=False)
    if before:
        require(read_target(api, target)==before, 'manual-change')
        link['backup'] = dict(snapshot=before, scope=link['scope'], profiles=link['profiles'])
    if spec.get('personalOnce') is not True:
        require(permitted(db, result['scope'], result['profiles'], api), 'consent-required')
    link['pending'] = dict(target=target, proposed=plan['proposed'], scope=result['scope'],
                           profiles=result['profiles'])
    save(db)  # Durable intent before the only network mutation. Never retry a POST.
    try:
        link['pending']['target'] = api.send(plan['proposed'], target)
        save(db)
        reconcile(db, link, api)
    except (Blocked, ValueError, KeyError, TypeError, OSError, AttributeError):
        raise Blocked('verification-required') from None
    return dict(action=plan['action'], verified=True, canRestore=bool(before),
                linked=renewal_token(result['key'],link))


def create_for_rotation(api,db,actor,spec,draft):
    # The caller holds lock and has checked explicit single-owner consent.
    key=binding(api,spec)
    require(key not in db['links'],'baseline')
    scope=consent_key(key,spec,draft)
    plan=planner.preview(draft,get=api.get,files=library_ui.data['files'],
        root=os.getenv('JELLYFIN_MUSIC_PATH','/data/music'),owner=api.actor,actor=api.actor,
        allowed=api.allowed,consents={api.actor:draft['profileIds']},capabilities=CAPS)
    require(plan['action']=='create',plan.get('reason','baseline'))
    require(plan['matches']==['matched']*len(draft['tracks']),'unresolved')

    def authorize():
        fresh=session_api()
        require(fresh.identity==api.identity and fresh.actor==api.actor and fresh.writable,'owner-session')
        require(scope==consent_key(key,spec,draft_for(spec)),'draft-unavailable')

    authorize()
    link=db['links'][key]=dict(pending=dict(target=None,proposed=plan['proposed'],
        scope=scope,profiles=draft['profileIds']))
    save(db,actor)
    try:
        link['pending']['target']=api.send(plan['proposed'],None,authorize=authorize)
        save(db,actor)
        reconcile(db,link,api,actor)
    except (Blocked,ValueError,KeyError,TypeError,OSError,AttributeError):
        raise Blocked('verification-required') from None
    return link


def session_api():
    require(jelly_config.enabled(), 'jellyfin-disabled')
    provider = current_app.config.get('PLAYLIST_OWNER_SESSION')
    session = provider() if provider else None
    require(session, 'owner-session')
    connection = current_app.config.get('PLAYLIST_CONNECTION', jelly_config.connection)
    return Transport(connection(), session)


def read_only_matches(api, body):
    require(planner.uid(body['owner']) == api.actor, 'wrong-owner')
    draft = draft_for(body)
    require(set(draft['profileIds']) <= {api.actor,'local'}, 'consent-required')
    audio = planner.index(api.get, api.actor, 'Audio')
    _, matches = planner.match_tracks(draft, api.get, library_ui.data['files'],
        os.getenv('JELLYFIN_MUSIC_PATH','/data/music'), api.actor, audio)
    return dict(action='blocked', readOnly=True, localOnly=False, canApply=False,
                matches=matches, blockers=['unsupported'], differences=[],
                exclusions=[i for i,x in enumerate(matches) if x not in ('matched','ambiguous')],
                ambiguities=[i for i,x in enumerate(matches) if x=='ambiguous'])


def renewal_token(key, link):
    return fingerprint([key, link['baseline'], link['scope']])


def update_linked(db, api, body):
    """One explicit save, only against the private snapshot shown at renewal."""
    require(body.get('confirm') is True and not current_app.config.get('READ_ONLY'), 'confirmation-required')
    spec = {k:body[k] for k in ('owner','draftId','revision')}
    key = binding(api,spec)
    link = db['links'].get(key)
    require(link and link.get('baseline') and 'pending' not in link and
            body.get('linked') == renewal_token(key,link), 'stale-preview')
    spec['personalOnce'] = True
    result = simulate(db,api,spec)
    plan = result['plan']
    require(result['profiles']==link['profiles'], 'wrong-profile')
    require(plan['action'] in ('update','unchanged') and plan['before']==link['baseline'],
            plan.get('reason','unverified'))
    require(plan['matches'] and all(m=='matched' for m in plan['matches']), 'unresolved')
    if plan['action']=='unchanged':
        link['scope'] = result['scope']
        save(db)
        return dict(action='unchanged',verified=True,linked=renewal_token(key,link))
    ticket = review(result,spec)
    return commit(db,api,dict(simulationId=ticket['simulationId'],confirm=True))


def handle(action, body):
    require(isinstance(body,dict), 'invalid-input')
    db = load()
    try:
        api = session_api()
    except Blocked as exc:
        if action!='preview':
            raise
        # A local simulation must neither infer remote visibility nor issue a ticket.
        draft = draft_for(body)
        files = library_ui.data['files']
        matches = ['unverified' if files.get(t['fileId'],{}).get('root')=='library'
                   else 'missing-file' for t in draft['tracks']]
        return dict(action='blocked',simulationId=secrets.token_hex(24),canApply=False,
                    localOnly=True,blockers=[str(exc)],differences=[],matches=matches,
                    exclusions=[i for i,x in enumerate(matches) if x=='missing-file'],
                    ambiguities=[])
    if not api.writable:
        require(action=='preview','unsupported')
        return read_only_matches(api, body)
    if action=='renew-linked':
        return update_linked(db,api,body)
    if action=='apply':
        return commit(db, api, body)
    spec = {k:body[k] for k in ('owner','draftId','revision')}
    key = binding(api, spec)
    if action=='consent':
        require(body.get('confirm') is True, 'confirmation-required')
        draft = draft_for(spec)
        profile = body.get('profileId', api.actor)
        require(profile in draft['profileIds'] and (profile==api.actor or
                (profile=='local' and api.actor==planner.uid(spec['owner']))), 'wrong-profile')
        grants = db['grants'].setdefault(consent_key(key, spec, draft), {})
        if body.get('grant') is True:
            grants[profile] = time.time()+30*86400
        else:
            grants.pop(profile,None)
            if key in db['links']:
                db['links'][key]['rotationRevocation'] = secrets.token_hex(16)
        save(db)
        return dict(granted=profile in grants)
    require(planner.uid(spec['owner'])==api.actor, 'wrong-owner')
    if action=='schedule':
        require(body.get('confirm') is True, 'confirmation-required')
        hours = body['intervalHours']
        require(type(hours) is int and hours in (0,6,12,24,168), 'invalid-interval')
        if hours:
            require(simulate(db,api,spec)['plan']['action']!='blocked','blocked')
            job = dict(spec=spec, hours=hours, next=time.time()+hours*3600)
            if api.device:
                import jelly_link
                saved = jelly_link.load(privacy.account())
                if saved and saved['deviceId']==api.device and saved['actor']==api.actor:
                    job['device'] = api.device
            db['schedules'][key] = job
        else:
            db['schedules'].pop(key,None)
        save(db)
        return dict(intervalHours=hours)
    require(action in ('preview','restore','recover'), 'invalid-input')
    if body.get('personalOnce') is True:
        spec['personalOnce'] = True
    spec['recover'] = action=='recover'
    spec['restore'] = action=='restore' or body.get('restore') is True
    result = review(simulate(db,api,spec),spec)
    schedule = db['schedules'].get(key,{})
    result.update(intervalHours=schedule.get('hours',0), lastReview=schedule.get('last'),
                  nextReview=schedule.get('next'))
    return result


@bp.post('/<action>')
def endpoint(action):
    try:
        with lock:
            return jsonify(handle(action,request.get_json()))
    except Blocked as exc:
        reason = str(exc)
    except (KeyError,ValueError,TypeError,AttributeError,OSError):
        reason = 'unverified'
    if action in ('preview','restore','recover'):
        return jsonify(action='blocked',simulationId=secrets.token_hex(24),canApply=False,
                       blockers=[reason],differences=[],exclusions=[],ambiguities=[],matches=[])
    return jsonify(error=reason),409


def tick(context):
    """Run due read-only reviews. context(spec) supplies an authorized Flask context."""
    if not module_policy.enabled('playlists') or not jelly_config.enabled():
        return
    with lock:
        account = privacy.account()
        db = load()
        for key, job in db['schedules'].items():
            if not module_policy.enabled('playlists'):
                return
            if job['next'] > time.time():
                continue
            try:
                with context(job['spec']):
                    require(privacy.account()==account,'wrong-account')
                    api = session_api()
                    require(api.writable and binding(api,job['spec'])==key,'server-changed')
                    result = simulate(db,api,job['spec'])
                    plan = result['plan']
                    job['last'] = dict(action=plan['action'],time=time.time(),
                        differences=delta((plan.get('before') or {}).get('ids',[]),
                                          (plan.get('proposed') or {}).get('ids',[])))
            except (Blocked,ValueError,TypeError,KeyError,OSError,AttributeError,HTTPException):
                job['last'] = dict(action='blocked',time=time.time())
            job['next'] = time.time()+job['hours']*3600
            save(db)
