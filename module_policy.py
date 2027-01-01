"""Local master switches. Provider configuration and credentials stay separate."""
from threading import RLock

KEYS = ('jellyfin','musicbrainz','acoustid','listenbrainz','lidarr','dlna','ollama','oidc','equalizer')
STORE = 'module-policy-v1'
lock = RLock()


def enabled(key):
    if key in FEATURES:
        return features()[key]
    if key not in KEYS:
        return False
    if key == 'oidc':
        import oidc_auth
        return oidc_auth.read().get('enabled') is True
    import community
    settings = community.get(STORE)
    if settings is None:
        return True
    return isinstance(settings,dict) and settings.get(key,True) is True


def set_enabled(key,value):
    if key not in KEYS or type(value) is not bool:
        raise ValueError('Module ou état invalide.')
    with lock:
        if key == 'oidc':
            import oidc_auth
            oidc_auth.set_module_enabled(value)
            return
        import community
        current = community.get(STORE)
        if current is not None and not isinstance(current,dict):
            raise ValueError('Configuration des intégrations invalide.')
        community.store(STORE,dict(current or {},**{key:value}))

# These switches are local features, independent of provider credentials.
FEATURES = ('discovery','playlists','metadata','health','organize','imports','multiformat')
MAINTENANCE = ('metadata','health','organize','multiformat')
PROFILE_STORE = 'operating-profile-v1'
PRESETS = {name:{key:key in active for key in FEATURES}
           for name,active in [('listening',FEATURES[:2]),('management',FEATURES[:5]),('full',FEATURES)]}


def features():
    import community
    stored = community.get(PROFILE_STORE)
    if stored is None:
        return PRESETS['full'].copy()
    return {key:isinstance(stored,dict) and stored.get(key) is True for key in FEATURES}


def profile():
    flags = features()
    name = next((name for name, preset in PRESETS.items() if flags == preset), 'custom')
    return dict(profile=name, modules=flags, presets=PRESETS)


def batch_allowed(options,flags=None):
    if flags is None:
        flags = features()
    if options.get('organize') is not None and not flags['organize']:
        return False
    return all(flags['multiformat' if op=='encode' else 'health' if op=='gain' else 'metadata']
               for op in options.get('ops',[]))
