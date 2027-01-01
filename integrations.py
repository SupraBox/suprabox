"""Local integration registry. Only code shipped in the image defines built-in modules.

Never import code, visit URLs, execute a probe or expose connection objects from a
provider manifest here. The inventory describes local configuration, not grants.
"""
import os
from dataclasses import dataclass
from typing import Callable

from flask import Blueprint, jsonify, request
import module_policy

import extensions
import jelly_config
import oidc_auth
import ollama_client
import pipeline as m
import preferences
import secret_store
from integration_capabilities import local_capabilities

bp = Blueprint('integrations', __name__)
EXTENSIONS = '/settings?section=extensions'
SETTINGS = '/settings?section=integrations'
ERRORS = (OSError, ValueError, RuntimeError, TypeError, KeyError, AttributeError)


@dataclass(frozen=True)
class Module:
    key: str
    name: str
    fr: str
    en: str
    href: str
    capabilities: tuple[str, ...]
    status: Callable[[], str]

    def describe(self):
        try:
            status = self.status()
        except ERRORS:
            status = 'error'
        return dict(id=self.key, name=self.name, origin='builtin', status=status,
                    capabilities=list(self.capabilities), description=dict(fr=self.fr, en=self.en),
                    href=self.href)


def _lidarr():
    if m.TARGET != 'lidarr':
        return 'disabled'
    return 'active' if os.getenv('LIDARR_URL') and secret_store.option('LIDARR_API_KEY') else 'error'


def _dlna():
    import relay_core
    if relay_core.enabled():
        return 'active' if relay_core.connected() else 'error'
    if not os.getenv('DLNA_BASE_URL'):
        return 'disabled'
    import dlna
    try:
        dlna.base()
    except dlna.Error:
        return 'error'
    return 'active'


def _local():
    def access(path, mode):
        return path.is_dir() and os.access(path, mode | os.X_OK)
    return local_capabilities(
        archive_read=access(m.ARCHIVE, os.R_OK), archive_write=access(m.ARCHIVE, os.W_OK),
        library_read=access(m.LIBRARY, os.R_OK), library_write=access(m.LIBRARY, os.W_OK),
        state_write=access(m.STATE, os.W_OK))


BUILTINS = (
    Module('jellyfin', 'Jellyfin',
           'Synchronise les favoris et playlists des comptes associés et signale les nouveaux fichiers.',
           'Sync linked accounts’ favorites and playlists and report new files.',
           SETTINGS+'#jellyPanel', ('favorites','playlists','notifications'),
           lambda: 'active' if jelly_config.configured() else 'available'),
    Module('oidc', 'Authelia · OIDC',
           'Gère la connexion unique et les rôles attribués par groupe.',
           'Manage single sign-on and group-based roles.',
           '/users?section=oidc', ('login','groups'),
           lambda: 'active' if oidc_auth.read()['enabled'] else 'disabled'),
    Module('ollama', 'Ollama',
           'Personnalise les suggestions de playlists avec un modèle local.',
           'Personalize playlist suggestions using a local model.',
           '/settings?section=intelligence', ('recommendations',),
           lambda: 'active' if ollama_client.config()['enabled'] else 'disabled'),
    Module('musicbrainz', 'MusicBrainz',
           'Identifie les éditions et propose les métadonnées des pistes.',
           'Identify releases and suggest track metadata.',
           '/settings?section=metadata', ('metadata',), lambda: 'available'),
    Module('acoustid', 'AcoustID',
           'Identifie la musique par empreinte selon le mode choisi à l’import.',
           'Match fingerprints according to your import settings.',
           '/settings#acoustid', ('fingerprints',),
           lambda: 'disabled' if m.MODE=='off' else 'active'),
    Module('listenbrainz', 'ListenBrainz',
           'Alimente les classements hebdomadaires et les statistiques d’écoute.',
           'Provide weekly charts and listening statistics.',
           '/settings#charts', ('charts','listens'),
           lambda: 'active' if preferences.overrides.get('CHARTS_ENABLED',True) else 'available'),
    Module('lidarr', 'Lidarr',
           'Transmet les imports à Lidarr si cette destination est choisie dans Docker.',
           'Hand imports to Lidarr when selected as the Docker import target.',
           '/settings#mounts', ('import',), _lidarr),
    Module('equalizer', 'EQ · SupraBox',
           'Égaliseur local dans le lecteur. Chaque compte choisit son profil et son intensité. Aucun fichier modifié.',
           'Local player equalizer. Each account chooses a preset and intensity. Files are untouched.',
           SETTINGS, ('equalizer','play'), lambda: 'active'),
    Module('dlna', 'DLNA',
           'Diffuse la musique vers un appareil du réseau local. Adresse configurée dans Docker.',
           'Cast music to a device on your network. Address configured in Docker.',
           SETTINGS+'#localOrigin', ('cast',), _dlna),
)


def _external(item):
    # Disjoint namespace, fixed links and permissions, even for an impersonating name.
    key = extensions.identifier(item['id'])
    name = extensions.text(item['name'])
    kind = item.get('kind')
    if kind not in (None,'search-link','wasm-chart','html-chart','json-chart'):
        raise ValueError()
    link = kind == 'search-link'
    status = 'active' if item['enabled'] is True else 'disabled'
    if item.get('status')=='error':
        status = 'error'
    return dict(id='external:'+key, name=name, origin='third-party', status=status,
                capabilities=['search-link' if link else 'charts'],
                href=EXTENSIONS, description=dict(
                    fr='Ouvre une recherche externe à ta demande.' if link else 'Fournit un classement pour Découverte.',
                    en='Open an external search on request.' if link else 'Supply a chart for Discover.'))


@bp.get('/admin/integrations')
def inventory():
    modules = []
    switches = {}
    for module in BUILTINS:
        card = module.describe()
        try:
            allowed = module_policy.enabled(module.key)
        except ERRORS:
            card['status']='error'
        else:
            switches[module.key]=allowed
            if not allowed:
                card['status']='disabled'
            elif card['status']=='disabled':
                card['status']='available'
        modules.append(card)
    caps = _local()
    modules.insert(1, dict(id='storage', name='Stockage local', origin='builtin',
                           status='active' if caps else 'error', capabilities=caps,
                           href='/storage', description=dict(
                               fr='Vérifie les volumes et les droits du traitement audio.',
                               en='Check volumes and audio processing permissions.')))
    try:
        with extensions._lock:
            items = extensions._load()
            switches.update({'external:'+k:v['enabled'] is True for k,v in items.items()})
        modules.extend([_external(item) for item in items.values()])
    except ERRORS:
        modules.append(dict(id='external:unavailable', name='Extensions', origin='third-party',
                            status='error', capabilities=[], href=EXTENSIONS, description=dict(
                                fr='La configuration des extensions est illisible.',
                                en='Could not read the extension settings.')))
    return jsonify(modules=modules,switches=switches)


@bp.post('/admin/integrations/toggle')
def toggle():
    body=request.get_json(silent=True)
    if (not isinstance(body,dict) or set(body)!={'id','enabled','confirmed'} or
            body['id'] not in module_policy.KEYS or type(body['enabled']) is not bool
            or body['confirmed'] is not True):
        return jsonify(error='Sélection ou confirmation invalide.'),400
    key,value=body['id'],body['enabled']
    try:
        with module_policy.lock:
            if value==module_policy.enabled(key):
                return jsonify(error='État modifié. Actualise les intégrations.'),409
            module_policy.set_enabled(key,value)
            if not value and key=='dlna':
                import dlna
                dlna.module_disabled()
            if not value and key=='ollama':
                import ollama_compare
                ollama_compare.module_disabled()
    except ValueError:
        return jsonify(error='Vérifie la configuration et l’accès administrateur local.'),409
    except (OSError,RuntimeError,KeyError,TypeError):
        return jsonify(error='Modification indisponible.'),503
    return jsonify(id=key,enabled=value)


@bp.route('/admin/operating-profile', methods=['GET','POST'])
def operating_profile():
    """Only explicit feature flags. Never rewrite provider or account settings."""
    with module_policy.lock:
        if request.method == 'POST':
            body = request.get_json(silent=True)
            flags = body.get('modules') if isinstance(body,dict) else None
            if (not isinstance(flags,dict) or set(body) != {'modules'}
                    or set(flags) != set(module_policy.FEATURES)
                    or not all(type(v) is bool for v in flags.values())):
                return jsonify(error='Sélection de modules invalide.'),400
            import community
            import batch
            import library_ui as lib
            current = module_policy.features()
            if any(current[k] and not flags[k] for k in module_policy.MAINTENANCE):
                if lib.state.get('busy') or batch.running:
                    return jsonify(error='Attends la fin du traitement avant de désactiver ces fonctions.'),409
                if lib.plan and not flags['multiformat' if lib.plan['kind']=='opus' else 'metadata']:
                    return jsonify(error='Termine ou écarte la simulation en cours.'),409
                if batch.active and batch.active['status'] in ('paused','review') and not module_policy.batch_allowed(batch.active['options'],flags):
                    return jsonify(error='Termine ou écarte le lot en attente.'),409
            if current != flags:
                community.store(module_policy.PROFILE_STORE,flags)
        return jsonify(module_policy.profile())
