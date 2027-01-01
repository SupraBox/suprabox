"""One directory per complete release. The only write API is ManualImport."""
import json
import os
import secret_store
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler



class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


http = build_opener(ProxyHandler({}), NoRedirect())


def enabled():
    import module_policy
    return module_policy.enabled('lidarr')


def require_enabled():
    if not enabled():
        raise ValueError('Lidarr désactivé. Active le module avant de reprendre la publication.')


def api(route, data=None, **query):
    require_enabled()
    url = os.environ['LIDARR_URL'].rstrip('/') + '/api/v1/' + route
    if query:
        url += '?' + urlencode(query)
    req = Request(url, None if data is None else json.dumps(data).encode(),
                  {'X-Api-Key': secret_store.option('LIDARR_API_KEY'), 'Content-Type': 'application/json'})
    with http.open(req, timeout=120) as response:
        return json.load(response)


def snapshot(folder):
    files = {}
    for p in folder.iterdir():
        if p.is_symlink() or not p.is_file() or p.suffix.lower() != '.opus':
            raise ValueError('Sous-dossier ou fichier autre que Opus, contrôle manuel')
        st = p.stat()
        if not st.st_size or not os.access(p, os.R_OK):
            raise ValueError('Fichier vide ou illisible')
        files[str(p)] = (st.st_size, st.st_mtime_ns, st.st_ino)
    return files


def tracks(release):
    return api('track', albumReleaseId=release)


def plan(folder, files):
    rows = api('manualimport', folder=str(folder), filterExistingFiles='false',
               replaceExistingFiles='false')
    if not rows or len(rows) != len(files) or {r['path'] for r in rows} != set(files):
        raise ValueError('Liste de pistes incomplète ou inconnue')
    batch, ids, groups = [], set(), set()
    for r in rows:
        if r.get('rejections') != [] or r.get('additionalFile') or len(r.get('tracks') or []) != 1:
            raise ValueError('Correspondance refusée ou ambiguë : ' + str(r.get('rejections')))
        artist = (r.get('artist') or {}).get('id')
        album = (r.get('album') or {}).get('id')
        release = r.get('albumReleaseId')
        tid = r['tracks'][0].get('id')
        if not all(isinstance(n, int) and n > 0 for n in (artist, album, release, tid)):
            raise ValueError('Artiste, album, édition ou piste non identifié')
        if tid in ids or r['size'] != files[r['path']][0] or not r.get('quality'):
            raise ValueError('Doublon, taille différente ou qualité inconnue')
        ids.add(tid)
        groups.add((artist, album, release))
        batch.append(dict(path=r['path'], artistId=artist, albumId=album,
                          albumReleaseId=release, trackIds=[tid], quality=r['quality'],
                          releaseGroup=r.get('releaseGroup'), indexerFlags=r.get('indexerFlags', 0)))
    if len(groups) != 1:
        raise ValueError('Plusieurs éditions dans le même dossier')
    info = api('album/' + str(album))
    if info.get('artistId') != artist or not any(
            x['id'] == release and x.get('monitored') for x in info['releases']):
        raise ValueError('Édition non sélectionnée dans Lidarr')
    expected = tracks(release)
    if ids != {t['id'] for t in expected} or len(expected) != len(ids):
        raise ValueError('Album incomplet pour cette édition')
    if any(t.get('trackFileId') for t in expected) or api('trackfile', albumId=album) != []:
        raise ValueError('Album déjà présent, même partiellement')
    return dict(name='ManualImport', importMode='move', replaceExistingFiles=False, files=batch)
