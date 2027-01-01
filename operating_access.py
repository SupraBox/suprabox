"""Feature checks after authentication, role checks and CSRF validation."""
from flask import request, jsonify, redirect
import module_policy as policy


def check(rule):
    if rule.startswith(('/static/', '/auth/')) or rule in ('/', '/library', '/dashboard', '/settings'):
        return
    flags = policy.features()
    maintenance = any(flags[k] for k in policy.MAINTENANCE)
    pages = {'/traitement': flags['imports'], '/maintenance': maintenance,
             '/discovery': flags['discovery'], '/playlists': flags['playlists']}
    if rule in pages:
        if not pages[rule]:
            path = '/maintenance' if rule == '/traitement' and maintenance else '/library'
            return redirect(path + ('?embedded=1' if request.args.get('embedded')=='1' else ''),303)
        return
    if all(flags.values()):
        return
    key = None
    if rule.startswith(('/import/', '/action/', '/repair/', '/edition-preview/', '/cover/', '/listen/preview/')):
        key = 'imports'
    elif rule.startswith('/discover'):
        key = 'discovery'
    elif rule.startswith(('/api/playlists','/api/music/')):
        # Resume, audio analysis and Jellyfin sign-in also serve the player.
        if not rule.startswith(('/api/playlists/resume','/api/playlists/session','/api/playlists/audio')):
            key = 'playlists'
    elif rule.startswith(('/maintenance/health','/maintenance/gain')):
        key = 'health'
    elif rule.startswith(('/admin/delivery','/admin/library-migrations')):
        key = 'multiformat'
    elif rule.startswith('/organize/'):
        key = 'organize'
    elif rule.startswith(('/corrections/', '/collection/editions/', '/collection/confirm-audio/')):
        key = 'metadata'
    elif rule == '/collection/<action>/<id>':
        action = request.view_args['action']
        if action == 'publish':
            import library_ui
            action = (library_ui.plan or {}).get('kind')
        if action in ('retag','retag-both','retag-opus'):
            key = 'metadata'
        elif action == 'opus':
            key = 'multiformat'
        elif action == 'remove':
            key = 'organize'
    elif rule.startswith('/batch') and not maintenance:
        return denied()
    if key and not flags[key]:
        return denied()


def denied():
    return jsonify(error='Module désactivé dans les intégrations.',code='module_disabled'),403
