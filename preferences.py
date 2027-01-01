"""Runtime preferences. Only whitelisted non-secret values reach the browser."""
import json
import os
from ipaddress import ip_address
from flask import has_request_context, request
from pathlib import PurePosixPath
import community as c
import pipeline as m
import trash
import performance
import jelly
import jelly_config
import dlna
import tags

def local_origin():
    # Keep an explicit legacy exception scoped to its exact original host.
    legacy=os.getenv('SUPRABOX_PLAYLIST_ORIGIN','').rstrip('/')
    try:
        if legacy.startswith('http://'):
            return dlna.base(legacy)
        return dlna.base()
    except dlna.Error:
        return ''


def local_allowed(origin=None):
    if 'QUICK_CONNECT_LAN' in overrides:
        return overrides['QUICK_CONNECT_LAN']
    return os.getenv('SUPRABOX_PLAYLIST_ORIGIN','').startswith('http://') and bool(
        local_origin() if origin is None else origin)


BITRATE_DEFAULTS={'Opus':192,'MP3':256,'AAC':192,'Vorbis':192,'WMA':192}
BITRATE_KEYS={codec:'MIN_'+codec.upper()+'_KBPS' for codec in BITRATE_DEFAULTS}

def bitrate_limits():
    saved=overrides
    return {codec:saved.get(key,BITRATE_DEFAULTS[codec]) for codec,key in BITRATE_KEYS.items()}


DEFAULTS=dict(DELIVERY_FORMAT='opus',MP3_KBPS=320,QUICK_CONNECT_LAN=False,FOLDER_LAYOUT='album',OPUS_KBPS=m.KBPS,STABILITY=int(os.getenv('STABILITY','180')),ACOUSTID_MODE=m.MODE,
              AUTO_PUBLISH=m.AUTO,CLEAN_INPUT=m.CLEAN,DELETE_ZIP_AFTER_EXTRACT=m.DELETE_ZIP,
              COMMUNITY_CACHE_DAYS=c.DAYS,JELLYFIN_MUSIC_PATH=os.getenv('JELLYFIN_MUSIC_PATH','/data/music'),
              DUPLICATES='ask',TRASH_DAYS=0,JELLYFIN_ENABLED=True,CHARTS_ENABLED=True,THEME='dark',ACCENT='green',
              MAINTENANCE_WORKERS=3,MAINTENANCE_AUTO_RESUME=False,**tags.DEFAULT_POLICY)
RANGES={'OPUS_KBPS':(96,320),'STABILITY':(0,86400),'COMMUNITY_CACHE_DAYS':(1,3650),'TRASH_DAYS':(0,3650),'MAINTENANCE_WORKERS':(1,8)}
DEFAULTS.update({key:BITRATE_DEFAULTS[codec] for codec,key in BITRATE_KEYS.items()})
RANGES.update({key:(64,320) for key in BITRATE_KEYS.values()})
POLLS={'COMMUNITY_AUTO':'auto','DISCOVERY_AUTO':'discovery-auto'}
overrides={}


def values(*, origin=None):
    return dict(DEFAULTS,**overrides)|{'QUICK_CONNECT_LAN':local_allowed(origin)}|{k:bool(c.get(v)) for k,v in POLLS.items()}


def validate(opts):
    for k,v in opts.items():
        if k not in DEFAULTS and k not in POLLS:
            raise ValueError('Paramètre inconnu')
        if k in RANGES:
            lo,hi=RANGES[k]
            if type(v)!=int or not lo<=v<=hi:
                raise ValueError(f'{k} doit être compris entre {lo} et {hi}.')
        elif k in tags.RULES:
            if v not in tags.RULES[k][1]:
                raise ValueError('Règle de métadonnées inconnue.')
        elif k=='ACOUSTID_MODE':
            if v not in ('off','fallback','always'):
                raise ValueError('Mode AcoustID inconnu.')
        elif k in ('DELIVERY_FORMAT','MP3_KBPS'):
            from delivery_profiles import Profile
            profile=Profile.from_settings(opts)
            if profile.format=='mp3' and m.TARGET!='direct':
                raise ValueError('MP3 réservé à la publication directe.')
        elif k=='DUPLICATES':
            if v not in ('ask','better','keep'):
                raise ValueError('Règle de doublons inconnue.')
        elif k=='FOLDER_LAYOUT':
            if v not in m.FOLDER_LAYOUTS:
                raise ValueError('Classement inconnu.')
        elif k=='ACCENT':
            if v not in ('green','orange','red','blue','violet'):
                raise ValueError('Couleur inconnue.')
        elif k=='THEME':
            if v not in ('dark','light','auto'):
                raise ValueError('Thème inconnu.')
        elif k=='JELLYFIN_MUSIC_PATH':
            if not isinstance(v,str) or not v.startswith('/') or '..' in PurePosixPath(v).parts or len(v)>1024 or not v.isprintable():
                raise ValueError('Indique un chemin Jellyfin absolu sans remontée de dossier.')
        elif type(v)!=bool:
            raise ValueError('Valeur booléenne attendue.')


def apply(opts):
    global overrides
    overrides=opts
    v=values()
    tags.policy={k:v[k] for k in tags.RULES}
    m.KBPS=v['OPUS_KBPS']
    m.MODE=v['ACOUSTID_MODE']
    m.AUTO=v['AUTO_PUBLISH'] and (m.TARGET!='direct' or os.access(m.LIBRARY,os.W_OK))
    m.CLEAN=v['CLEAN_INPUT'] and os.access(m.INBOX,os.W_OK)
    m.DELETE_ZIP=v['DELETE_ZIP_AFTER_EXTRACT']
    c.DAYS=v['COMMUNITY_CACHE_DAYS']
    c.state['auto']=v['COMMUNITY_AUTO']
    jelly.notifications=v['JELLYFIN_ENABLED']
    os.environ['JELLYFIN_MUSIC_PATH']=v['JELLYFIN_MUSIC_PATH']
    trash.days=v['TRASH_DAYS']
    return v['STABILITY']


def init():
    saved=c.get('settings-v1') or {}
    if 'SNEP_ENABLED' in saved:
        saved=dict(saved)
        saved.setdefault('CHARTS_ENABLED',saved.pop('SNEP_ENABLED'))
        validate(saved)
        c.store('settings-v1',saved)
    validate(saved)
    return apply(saved)


def transport_status():
    """Report the effective WSGI scheme. Never promote a request from raw headers."""
    if not has_request_context():
        return None
    configured = os.getenv('TRUSTED_PROXY', '').strip()
    proxy = 'unset'
    if configured:
        try:
            # Mirror server.py and Waitress's exact peer comparison.
            expected = str(ip_address(configured))
            proxy = 'matched' if request.remote_addr == expected else 'different'
        except ValueError:
            proxy = 'invalid'
    return dict(https=request.is_secure, proxy=proxy)


def describe():
    origin = local_origin()
    with performance.measure('disk'):
        access = dict(inbox=os.access(m.INBOX,os.W_OK),library=os.access(m.LIBRARY,os.W_OK),
                      archive=os.access(m.ARCHIVE,os.W_OK),jelly=jelly_config.configured(),
                      trash=trash.timestamps())
    return dict(values=values(origin=origin),localOrigin=origin,transport=transport_status(),metadataRules=tags.RULES,
                defaults=DEFAULTS,overrides=list(overrides),target=m.TARGET,**access)


def save(body):
    if not isinstance(body,dict) or not isinstance(body.get('changes'),dict):
        raise ValueError('Requête incorrecte')
    changes=body['changes']
    validate(changes)
    old=values()
    if changes.get('QUICK_CONNECT_LAN') and not old['QUICK_CONNECT_LAN']:
        if not local_origin():
            raise ValueError('Adresse locale de SupraBox absente ou invalide. Vérifie le réglage DLNA.')
        if body.get('confirm') is not True:
            raise ValueError('Confirme la connexion HTTP non chiffrée.')
    if body.get('finishSetup') is True:
        expected=body.get('previous')
        if (not set(changes)<= {'DELIVERY_FORMAT','OPUS_KBPS','MP3_KBPS','STABILITY','THEME'}
                or not isinstance(expected,dict) or set(expected)!=set(changes)
                or any(old[k]!=v for k,v in expected.items())):
            raise ValueError('Les réglages ont changé. Recharge la page avant de continuer.')
    opts=overrides.copy()
    for k,v in changes.items():
        if k in POLLS:
            continue
        # Keep explicit choices even if the current image has the same default.
        opts[k]=v
    if changes.get('CLEAN_INPUT') and not os.access(m.INBOX,os.W_OK):
        raise ValueError('Le dossier d’entrée est en lecture seule.')
    if changes.get('AUTO_PUBLISH') and m.TARGET=='direct' and not os.access(m.LIBRARY,os.W_OK):
        raise ValueError('La bibliothèque est en lecture seule.')
    if changes.get('DUPLICATES')=='better' or (changes.get('TRASH_DAYS') and changes['TRASH_DAYS']!=old['TRASH_DAYS']) or any(
            changes.get(k) and not old[k] for k in ('CLEAN_INPUT','AUTO_PUBLISH','DELETE_ZIP_AFTER_EXTRACT')):
        if body.get('confirm') is not True:
            raise ValueError('Confirme les opérations automatiques avant de les activer.')
    entries = {'settings-v1':opts}
    entries.update({key:changes[k] for k,key in POLLS.items() if k in changes})
    if body.get('finishSetup') is True:
        entries['setup-pending-v1']=False
    c.store_many(entries)
    return apply(opts)
