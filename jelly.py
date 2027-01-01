"""Notify Jellyfin only after successful publication. Persist failed requests."""
import json
import os
import uuid
import threading
from pathlib import PurePosixPath
import requests
import jelly_config as jc
import pipeline as m


notifications=True
_lock=threading.RLock()

def enabled():
    return os.getenv('SUPRABOX_SANDBOX')!='1' and notifications and jc.enabled() and jc.configured()


def queue():
    return m.STATE/'jellyfin'


def status():
    return dict(enabled=enabled(),pending=len(list(queue().glob('*.json')))+int(_scan_file().exists()),
                last=(queue()/'status').read_text() if (queue()/'status').exists() else '')


def retry():
    with _lock:
        _deliver()
        if enabled():
            _retry_scan(jc.connection())


def _deliver():
    if not enabled():
        return
    cfg=jc.connection()
    folder=queue()
    for path in sorted(folder.glob('*.json'),key=lambda p:p.stat().st_mtime_ns):
        if not enabled():
            return
        root=PurePosixPath(os.getenv('JELLYFIN_MUSIC_PATH','/data/music'))
        try:
            m.require(root.is_absolute(),'Racine invalide')
            changes=json.loads(path.read_text())
            payload={'Updates':[dict(Path=str(root/rel),UpdateType=kind) for rel,kind in changes]}
            res=jc.measured_request(requests.post, cfg['url']+'/Library/Media/Updated',
                headers=jc.headers(cfg),
                json=payload,timeout=10,allow_redirects=False)
            if res.status_code not in (200,204):
                (folder/'status').write_text(f'Échec HTTP {res.status_code}')
                break
            path.unlink()
            (folder/'status').write_text(f'Notification acceptée · {len(changes)} piste(s)')
        except (requests.RequestException,ValueError):
            (folder/'status').write_text('Échec de connexion à Jellyfin')
            break


def notify(paths,kind):
    if not enabled():
        return
    queue().mkdir(exist_ok=True)
    file=queue()/(uuid.uuid4().hex+'.tmp')
    file.write_text(json.dumps([(str(p.relative_to(m.LIBRARY)),kind) for p in paths]))
    with _lock:
        if not enabled():
            file.unlink()
            return
        file.rename(file.with_suffix('.json'))
        _deliver()


def _scan_file():
    return queue()/'music.scan'


def _request_scan(cfg,root):
    """Refresh only the music collection whose configured location exactly matches."""
    headers=jc.headers(cfg)
    base=cfg['url'].rstrip('/')
    response=jc.measured_request(requests.get, base+'/Library/VirtualFolders',headers=headers,timeout=10,allow_redirects=False)
    if response.status_code!=200:
        return f'Identification de la bibliothèque impossible · HTTP {response.status_code}'
    folders=response.json()
    if not isinstance(folders,list) or not root.is_absolute() or root==PurePosixPath('/') or '..' in root.parts:
        return 'Configuration de la bibliothèque à vérifier'
    matches=[f for f in folders if isinstance(f,dict) and str(f.get('CollectionType')).casefold()=='music'
             and isinstance(f.get('Locations'),list)
             and any(isinstance(p,str) and PurePosixPath(p)==root for p in f['Locations'])]
    if len(matches)!=1:
        return 'Bibliothèque musicale absente ou ambiguë · vérifie le chemin Jellyfin'
    ident=uuid.UUID(str(matches[0].get('ItemId')))
    if not ident.int:
        return 'Identifiant de bibliothèque invalide'
    response=jc.measured_request(requests.post, base+'/Items/'+ident.hex+'/Refresh',headers=headers,timeout=10,
        params=dict(metadataRefreshMode='None',imageRefreshMode='None',
                    replaceAllMetadata='false',replaceAllImages='false'),allow_redirects=False)
    if response.status_code not in (200,202,204):
        return f'Analyse musicale refusée · HTTP {response.status_code}'
    return ''


def request_music_scan():
    if not enabled():
        return 'Désactivé'
    with _lock:
        if not enabled():
            return 'Désactivé'
        folder=queue()
        folder.mkdir(exist_ok=True)
        _scan_file().touch()
        return _retry_scan(jc.connection())


def _retry_scan(cfg):
    path=_scan_file()
    if not path.exists():
        return ''
    if any(queue().glob('*.json')):
        message='Analyse musicale en attente des notifications'
    else:
        try:
            error=_request_scan(cfg,PurePosixPath(os.getenv('JELLYFIN_MUSIC_PATH','/data/music')))
            if not error:
                path.unlink()
                message='Analyse musicale demandée · fin non vérifiée'
            else:
                message='Analyse en attente · '+error
        except (requests.RequestException,ValueError,TypeError):
            message='Analyse en attente · réponse Jellyfin indisponible ou invalide'
    (queue()/'status').write_text(message)
    return message
