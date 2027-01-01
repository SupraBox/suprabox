"""Flask route inventory. Missing rules, methods, roles and mixed actions fail closed.

Personal endpoints must additionally enforce object ownership in their modules.
The cast ticket is a capability checked by cast_media, never a browser session.
"""
import re

from flask import abort, g, jsonify, redirect, request

import accounts


PUBLIC, MEMBER, ADMIN = 'public', 'user', 'admin'
ROUTES = {}


def _register(level, method, rules):
    for rule in rules.split():
        key = method, rule
        if key in ROUTES:
            raise RuntimeError(rule)
        ROUTES[key] = level


_register(ADMIN,'GET','/admin/service-access')
_register(ADMIN,'POST','/admin/service-access /admin/system-updates/agents/<agent_id>/revoke')
_register('service','GET','/api/v1/status /api/v1/albums /api/v1/bridge-player')
_register('service','POST','/api/v1/bridge-player')
_register(ADMIN,'POST','/admin/agents/pair')
_register(PUBLIC,'POST','/api/v1/agents/pair')
_register('agent','POST','/api/v1/agents/status')
_register('agent','GET','/api/v1/display')
_register('relay','POST','/api/v1/relay/poll')
_register('service','POST','/api/v1/pair')
_register(PUBLIC, 'GET', '/api/language /health /login /auth/session /auth/oidc/start /auth/oidc/callback')
# Login checks the anonymous CSRF token in auth_ui.
_register(PUBLIC, 'POST', '/auth/login')
_register(MEMBER, 'GET', '''
    /api/player/eq-profiles /api/player/eq/<fid> /api/listens /api/listens/favorites /api/playlists/shared /api/playlists/shared/<key>
    / /dashboard /account /library /discovery /playlists /api
    /collection/links/<id> /collection /collection/state /collection/album/<id>
    /collection/variants /collection/insights /collection/insights/albums /collection/insights/tempo
    /discover/state /discover/list /discover/home /discover/art/<source>/<digest>
    /api/playlists /api/playlists/home /api/playlists/session
''')
_register(MEMBER, 'POST', '''
    /listen/outputs /api/listens /api/listens/favorites /api/listens/consent /api/listens/clear /api/listens/flush
    /api/music/recommendations /api/music/radio /api/playlists/shared
    /collection/links /auth/logout /discover/sync
    /api/playlists/suggestions /api/playlists/preview /api/playlists/label
    /api/playlists/dynamic /api/playlists/zone /api/playlists/renew /api/playlists/weekly /api/playlists/save /api/playlists/notes
    /api/playlists/compose /api/playlists/session/start /api/playlists/session/check
    /api/playlists/session/logout
''')
_register(MEMBER, 'POST', '/api/language /api/player/fade /api/player/eq-profiles')
for method in ('GET','POST'):
    _register(MEMBER, method, '/api/playlists/resume')
    _register(ADMIN, method, '''
        /admin/operating-profile /admin/extensions /admin/library-migrations /admin/delivery /admin/users /admin/oidc /admin/jellyfin /admin/ollama
        /admin/ollama/compare /api/backups /api/playlists/audio /preferences
        /maintenance/health /maintenance/gain /dependencies /admin/system-updates /api/player/tv
    ''')
_register(ADMIN, 'GET', '''
    /admin/integrations /users /traitement /maintenance /storage /settings /performance /api/performance /api/storage /api/activity
    /simulation/progress /collection/trash /collection/preview
    /collection/output/<id>/<int:index> /collection/editions/album/<aid>
    /corrections/history /corrections/history/<key> /organize/history
    /organize/progress/<ticket> /batch /batch/history /batch/<batch_id>/<album_id>
    /listen/preview/<jid> /cover/<id> /repair/options
''')
_register(ADMIN, 'POST', '''
    /admin/integrations/toggle /collection/trash/empty /collection/community /collection/confirm-audio/<aid>
    /collection/<action>/<id> /corrections/compare /corrections/simulate
    /corrections/<action> /organize/<action> /maintenance/health/duplicate
    /batch/<action> /import/zip /import/zip/<token> /listen/dlna
    /import/bulk/<id> /import/editions/<id> /import/mapping/<id> /import/decision/<action>/<id>
    /repair/apply /repair/simulate /edition-preview/<id> /action/<action>/<id>
''')
_register('mixed', 'GET', '''
    /static/<path:filename> /listen/cast/<ticket> /listen/<operation>/<key>
    /collection/<kind>/<id>
''')
_register('mixed', 'POST', '/discover /api/playlists/jellyfin/<action>')

PAGES = frozenset('/ /dashboard /account /library /discovery /playlists /traitement /maintenance /storage /settings /performance /users'.split())
LOGIN_ASSETS = frozenset('language.js login.css login.js favicon.svg style.css app.webmanifest icon-180.png icon-192.png icon-512.png'.split())
# Includes dependencies imported by library.html. These scripts grant no API rights.
MEMBER_ASSETS = frozenset('''
    external-links.js external-links.css library-beta.js library-beta.css navigation.js zone.js dashboard.js dashboard.css discovery.js discovery.css home.js
    playlists.js playlists.css library.js library.css community.js corrections.js
    editions.js repair.css repair.js simulation.js tagDiff.css tagDiff.js trash.js
    radio-ui.js radio-ui.css listens-ui.js listens-ui.css listening.js listen-history.js hearts.js radio-player.js
    equalizer.js eq-audio.js eq-ui.js eq-ui.css
    install.js session-queue.js session-view.js session-view.css shared-output.js browser-remote.js player.css player.js player-tools.js audio-engine.js player-access.js player-resume.js signal.js dlna.js
'''.split())
ADMIN_ASSETS = frozenset('''
    operating-profile.js operating-profile.css users.js users.css app.js backups.js gain-audit.css gain-audit.js health.css health.js
    maintenance.css maintenance.js organize.js integrations.css integrations.js extensions.js settings.css settings.js bridge-agents.js setup.css setup.js storage-trash.js
    performance.js performance.css storage.css storage.js admin-beta.css admin-beta.js upload.js
'''.split())


def register_browser_remote():
    ROUTES['POST','/api/player/browsers'] = MEMBER


def register_admin_beta():
    # Keep permission inventory aligned when this optional blueprint is absent.
    ROUTES.update({('GET','/admin/schedule'):ADMIN, ('POST','/admin/schedule'):ADMIN,
                   ('GET','/admin/recovery'):ADMIN})


def _mixed(rule):
    args = request.view_args
    if rule == '/static/<path:filename>':
        name = args['filename']
        for assets, level in ((LOGIN_ASSETS,PUBLIC),(MEMBER_ASSETS,MEMBER),(ADMIN_ASSETS,ADMIN)):
            if name in assets:
                return level
        # HTML must pass through its page route.
    elif rule == '/listen/cast/<ticket>' and request.endpoint == 'cast_media':
        return PUBLIC
    elif rule == '/listen/<operation>/<key>' and args['operation'] in ('stream','gain','waveform','signal','lyrics'):
        if re.fullmatch('[a-f0-9]{32}', args['key']):
            return MEMBER
        if re.fullmatch('[a-f0-9]{32}-[0-9]{1,6}', args['key']):
            return ADMIN
    elif rule == '/collection/<kind>/<id>':
        return {'cover':MEMBER, 'tags':ADMIN}.get(args['kind'])
    elif rule == '/api/playlists/jellyfin/<action>':
        if args['action'] in ('preview','apply','consent','schedule','restore','recover'):
            return MEMBER
    elif rule == '/discover':
        data = request.get_json(silent=True)
        if isinstance(data, dict):
            action = data.get('action')
            if action in ('level','mark','ignore'):
                return MEMBER
            if action in ('auto','stop','chart','artists','artwork'):
                return ADMIN
    return None


def guard():
    if request.url_rule is None:
        # Keep Flask's 404/405 responses. No view may execute without a rule.
        abort(405 if getattr(request.routing_exception, 'code', None)==405 else 404)
    rule = request.url_rule.rule
    method = request.method
    if method == 'HEAD':
        # Several legacy views treat every non-GET verb as a write.
        if ('POST',rule) in ROUTES or rule in ('/auth/oidc/start','/auth/oidc/callback'):
            abort(405)
        method = 'GET'
    level = ROUTES.get((method,rule))
    if level == 'mixed' and method == 'GET':
        level = _mixed(rule)
    if level == 'agent':
        import bridge_agents
        return bridge_agents.authorize()
    if level == 'relay':
        import relay_core
        if not relay_core.identity():
            abort(403)
        return
    if level == 'service':
        import service_api
        return service_api.authorize()
    if level == PUBLIC:
        return
    user = accounts.current_user()
    if user is None:
        if method == 'GET' and rule in PAGES and 'text/html' in request.headers.get('Accept',''):
            if rule!='/' and request.headers.get('Sec-Fetch-Dest')!='iframe':
                return redirect('/login?next='+rule)
            return redirect('/login')
        return jsonify(error='Connexion requise.'),401
    if (not isinstance(user,dict) or not isinstance(user.get('id'),str) or not user['id']
            or user.get('role') not in (MEMBER,ADMIN)):
        abort(403)
    g.access_user = {k:user[k] for k in ('id','username','role','provider')}
    if method == 'POST':
        if accounts.check_csrf() is not True:
            abort(403)
        if level == 'mixed':
            level = _mixed(rule)
    if level != MEMBER and not (level == ADMIN and user['role'] == ADMIN):
        abort(403)

    import operating_access
    return operating_access.check(rule)


def restrict_response(response):
    """Keep task state, local paths and technical errors out of shared views."""
    if (getattr(g,'access_user',{}).get('role') != MEMBER or response.status_code != 200
            or not response.is_json or request.url_rule is None):
        return response
    rule = request.url_rule.rule
    if rule not in ('/collection','/collection/album/<id>','/collection/state',
                    '/collection/insights','/discover/state'):
        return response
    body = response.get_json()
    if rule == '/collection/state':
        body = dict(revision=body['revision'], busy=False, message='', error='', indexing='',
                    preview=None, previewInfo=None, writeFlac=False, writeOpus=False,
                    community=dict(version=body['community'].get('version',0),busy=False),
                    jelly=dict(enabled=False,pending=0))
    elif rule == '/collection':
        body.update(errors=[],count=0)
        for album in body['albums']:
            album.pop('audioVersion',None)
    elif rule == '/collection/album/<id>':
        for key in ('version','audioVersion'):
            body.pop(key,None)
        for f in body['files']:
            for key in ('rel','stamp','fp'):
                f.pop(key,None)
    elif rule == '/collection/insights':
        body['storage'] = []
    elif rule == '/discover/state':
        body.update(errors=[],message='',busy=False,done=0,total=0)
    response.set_data(jsonify(body).get_data())
    return response
