"""Public album and artist links. Only indexed UUIDs leave the server."""
import re
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit

from flask import abort, jsonify, request
import requests

import catalog
import community
import personal
import module_policy

# Label, search template, trusted hosts and canonical resource paths.
# Never pass through provider query strings, redirects or arbitrary domains.
SERVICES = {
    'musicbrainz': ('MusicBrainz', 'https://musicbrainz.org/search?query={q}&type={kind}', (), ''),
    'spotify': ('Spotify', 'https://open.spotify.com/search/{q}',
                ('open.spotify.com',), r'/(?:intl-[a-z]{2}/)?{kind}/[A-Za-z0-9]+'),
    'apple': ('Apple Music', 'https://music.apple.com/search?term={q}',
              ('music.apple.com',), r'/[a-z]{2}/{kind}/(?:[^/]+/)?[0-9]+'),
    'deezer': ('Deezer', 'https://www.deezer.com/search/{q}',
               ('www.deezer.com', 'deezer.com'), r'/(?:[a-z]{2}/)?{kind}/[0-9]+'),
    'discogs': ('Discogs', 'https://www.discogs.com/search/?q={q}&type={kind}',
                ('www.discogs.com', 'discogs.com'), r'/{kind}/[0-9]+(?:-[^/]+)?'),
    'qobuz': ('Qobuz', 'https://www.qobuz.com/fr-fr/search?q={q}',
              ('open.qobuz.com', 'play.qobuz.com', 'www.qobuz.com'),
              r'/(?:[a-z]{2}-[a-z]{2}/)?{kind}/(?:[^/]+/)?[a-zA-Z0-9]+'),
    'amazon': ('Amazon Music', 'https://music.amazon.fr/search/{q}',
               tuple('music.amazon.'+suffix for suffix in
                     ('fr', 'com', 'de', 'it', 'es', 'co.uk', 'ca', 'co.jp', 'com.au')),
               r'/{kind}s/[A-Za-z0-9]{10}(?:/[^/]+)?'),
    'youtube': ('YouTube Music', 'https://music.youtube.com/search?q={q}',
                ('music.youtube.com',), r'/channel/UC[A-Za-z0-9_-]+'),
    'wikipedia': ('Wikipédia', 'https://fr.wikipedia.org/w/index.php?search={q}',
                  ('fr.wikipedia.org', 'en.wikipedia.org'), r'/wiki/[^/]+'),
}
slots = threading.BoundedSemaphore(2)


def preferences(extra=None):
    if extra is None:
        import extensions
        extra=extensions.search_services()
    available={**SERVICES,**extra}
    key = personal.prefix('local') + 'external-links'
    if request.method == 'POST':
        body = request.get_json(silent=True)
        if (not isinstance(body, list) or len(body) > len(available)
                or any(not isinstance(k, str) or k not in available for k in body)
                or len(set(body)) != len(body)):
            abort(400)
        community.store(key, body)
    saved = community.get(key)
    return list(available) if saved is None else [k for k in saved if k in available]


def relations(data, kind):
    result = {}
    for rel in data.get('relations', []):
        if not isinstance(rel, dict) or rel.get('ended') or rel.get('target-type') != 'url':
            continue
        target = rel.get('url')
        raw = target.get('resource') if isinstance(target, dict) else None
        if not isinstance(raw, str) or not raw.startswith('https://') or '\\' in raw:
            continue
        try:
            url = urlsplit(raw)
        except ValueError:
            continue
        for key, (_, _, hosts, pattern) in SERVICES.items():
            if url.netloc not in hosts:
                continue
            path = url.path.rstrip('/')
            if any(unquote(part) in ('.', '..') for part in path.split('/')):
                continue
            if key == 'youtube' and kind == 'album':
                ids = parse_qs(url.query).get('list', [])
                if path == '/playlist' and len(ids) == 1 and re.fullmatch(r'[A-Za-z0-9_-]+', ids[0]):
                    result.setdefault(key, 'https://music.youtube.com/playlist?list='+ids[0])
                continue
            if key == 'wikipedia' and (kind != 'artist' or ':' in unquote(path)):
                continue
            resource = {('discogs', 'album'): '(?:master|release)',
                        ('qobuz', 'artist'): '(?:artist|interpreter)'}.get((key, kind), kind)
            if re.fullmatch(pattern.replace('{kind}', resource), path):
                result.setdefault(key, 'https://' + url.netloc + path)
    return result


def lookup(entity, uid, kind, resolve):
    key = f'url-rels-v2:{entity}:{uid}'
    stamp, cached = community.cache.get(key, (0, {}))
    if time.time() - stamp < community.DAYS*86400:
        return cached, 'ready'
    if not module_policy.enabled('musicbrainz'):
        return cached, 'offline'
    if not resolve:
        return cached, 'pending'
    if not slots.acquire(blocking=False):
        return cached, 'offline'
    try:
        inc = 'url-rels release-groups' if entity == 'release' else 'url-rels'
        data = community.remote('mb', f'https://musicbrainz.org/ws/2/{entity}/{uid}',
                                params={'fmt': 'json', 'inc': inc}, allow_redirects=False)
        if not isinstance(data, dict) or data.get('id') != uid or not isinstance(data.get('relations'), list):
            return cached, 'offline'
        links = relations(data, kind)
        group = data.get('release-group')
        if entity == 'release' and isinstance(group, dict) and isinstance(group.get('id'), str):
            links['_group'] = catalog.mbid(group['id'])
        community.store(key, links)
        return links, 'ready'
    except (requests.RequestException, ValueError):
        return cached, 'offline'
    finally:
        slots.release()


def identities(album, field):
    return {catalog.mbid(f[field]) for f in album['files'] if f.get(field)}


def identity(album, kind):
    if kind == 'artist':
        ids = identities(album, 'artistId')
        return 'artist', next(iter(ids)) if len(ids) == 1 else None
    groups = identities(album, 'groupId')
    releases = identities(album, 'release')
    if len(groups) > 1:
        return None, None
    if len(releases) == 1:
        return 'release', next(iter(releases))
    return 'release-group', next(iter(groups), None)


def describe(album):
    kind = request.args.get('kind')
    if kind not in ('album', 'artist'):
        abort(400)
    import extensions
    extra=extensions.search_services()
    order = preferences(extra)
    active = [k for k in order if kind == 'artist' or k != 'wikipedia']
    artist = album.get('displayArtist') or album['artist']
    title = artist if kind == 'artist' else album['album']
    query = quote(artist if kind == 'artist' else artist+' '+title, safe='')
    entity, uid = identity(album, kind)
    links, state = {}, 'unknown'
    if uid:
        state = 'ready'
        if any(k != 'musicbrainz' for k in active):
            resolve = request.args.get('resolve') == '1'
            links, state = lookup(entity, uid, kind, resolve)
            # Supplement an exact edition only with its verified parent.
            group = links.get('_group')
            if entity == 'release' and group:
                tagged = identities(album, 'groupId')
                if tagged and tagged != {group}:
                    links, state = {}, 'conflict'
                elif state == 'ready' and any(k != 'musicbrainz' and k not in links for k in active):
                    shared, state = lookup('release-group', group, kind, resolve)
                    links = {**shared, **links}
        if entity == 'release' and 'amazon' not in links and state != 'conflict':
            cached = community.get('mb:'+uid) or {}
            if cached.get('amazon'):
                record = {'target-type': 'url', 'url': {'resource': cached['amazon']}}
                amazon = relations({'relations': [record]}, kind).get('amazon')
                if amazon:
                    links = dict(links, amazon=amazon)
        links = dict(links, musicbrainz=f'https://musicbrainz.org/{entity}/{uid}')
    services = []
    for key, (label, template, _, _) in SERVICES.items():
        category = kind
        if kind == 'album':
            category = 'release_group' if key == 'musicbrainz' else 'release'
        search = template.format(q=query, kind=category)
        if key == 'wikipedia' and kind != 'artist':
            search = None
        services.append(dict(id=key, label=label, url=links.get(key, search), direct=key in links))
    for key,(label,template) in extra.items():
        services.append(dict(id=key,label=label,url=template.replace("{q}",query),direct=False))
    return jsonify(title=title, order=order, services=services, state=state)
