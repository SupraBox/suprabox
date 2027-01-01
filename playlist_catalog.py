"""Local playback inventory. Profile permissions are supplied by the caller."""
from collections import defaultdict
import os
from pathlib import Path

import catalog
from playlist_dates import normalize
import library_ui as lib
from playback import TYPES


ALIASES={'hip hop':'hip-hop','hiphop':'hip-hop','métal':'metal','électro':'electro'}


def readable(f):
    try:
        return os.access(catalog.checked(f),os.R_OK)
    except (ValueError,RuntimeError,OSError):
        return False


def _track(f, *, indexed=False):
    artist=(f.get('trackArtist') or f['artist']).strip()
    title=f['title'].strip()
    duration=round(f['seconds']*1000)
    if not artist or not title or duration<=0 or Path(f['rel']).suffix.lower() not in TYPES:
        return None
    if indexed:
        # Metadata only. Never return a path, open a stream or authorize playback here.
        rel = Path(f['rel'])
        if (not f.get('stamp') or f.get('root') not in ('archive','library')
                or rel.is_absolute() or '..' in rel.parts):
            return None
    elif not readable(f):
        return None
    genres={catalog.norm(g) for g in f.get('genres') or [f.get('genre','')]}
    return dict(fileId=f['id'],recordingId=f.get('recording') or None,
                releaseId=f.get('release') or None,releaseTrackId=f.get('trackid') or None,
                title=title,artist=artist,album=f.get("album") or "",durationMs=duration,playable=True,
                genres=sorted({ALIASES.get(g,g) for g in genres if g}),
                originalYear=normalize(f.get('originalYear')),
                releaseYear=normalize(f.get('year')) or normalize(f.get('releaseYear')),
                explicit=f.get('explicit'),
                traits=[],energy=None,bpm=None)


def _copies(files):
    # A matched catalog row may bridge different disc layouts. Never collapse
    # ambiguous positions or conflicting recordings solely on title.
    if len(files)<2 or len({f['codec'] for f in files})!=len(files):
        return False
    times=[f['seconds'] for f in files]
    if max(times)-min(times)>2:
        return False
    ids={f['recording'] for f in files if f.get('recording')}
    if len(ids)>1:
        return False
    if files[0].get('row') or (ids and all(f.get('recording') for f in files)):
        return True
    return (len({f.get('release') for f in files if f.get('release')})<=1 and
            len({(catalog.norm(f['title']),catalog.norm(f.get('trackArtist') or f['artist']))
                 for f in files})==1)


def _complete(item, alternatives):
    # A recording can have several editions. Keep the chosen file's dates
    # and fill gaps only when readable, authorized copies agree.
    for alt in alternatives:
        item['genres']=item['genres'] or alt['genres']
    for field in ('originalYear','releaseYear'):
        if item[field] is not None or (field=='releaseYear' and not item['releaseId']):
            continue
        values={alt[field] for alt in alternatives if alt[field] is not None and
                (field=='originalYear' or alt['releaseId']==item['releaseId'])}
        if len(values)==1:
            item[field]=values.pop()


def tracks(available=None, *, indexed=False):
    """Pass the intersection of exact file IDs for all participating profiles.

    indexed=True is only for estimates at the current library revision.
    With no argument this returns the local player's inventory only. It grants
    no Jellyfin or profile rights and supplies no family approvals or history.
    """
    allowed=None if available is None else set(available)
    albums,index=lib.albums,lib.data['files']
    result={}
    for album in albums.values():
        groups=defaultdict(list)
        for f in album['files']:
            fid=f['id']
            if allowed is not None and fid not in allowed:
                continue
            if fid not in index or index[fid]['stamp']!=f['stamp']:
                continue
            position=(f['disc'],f['n']) if f['n'] else fid
            groups[f.get('row') or position].append(f)
        for files in groups.values():
            copies=_copies(files)
            for f in sorted(files,key=lambda x:(x['root']!='library',x['codec']!='Opus',x['id'])):
                item=_track(f,indexed=indexed)
                if item:
                    if copies and not all(item[k] for k in ('genres','originalYear','releaseYear')):
                        alternatives=[alt for other in files if other is not f and (alt:=_track(other,indexed=indexed))]
                        _complete(item,alternatives)
                    result[f['id']]=item
                    if copies:
                        break
    return list(result.values())
