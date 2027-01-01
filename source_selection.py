"""Read-only selection for one authorized catalog snapshot (0.8.1).

Build Sources(lib.data['files'], available=allowed_ids) per request, after
intersecting profile inventories. Rebuild on permission or catalog changes.
Use the full file index, not playlist rows already reduced to one format.
An anchor identifies an occurrence. An explicit ID pins one physical file.
Streaming must still revalidate rights and the selected file's stamp.
"""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations
import math
import os
from pathlib import Path

import acoustic
import catalog
import performance
from library_editions import mastering


_album_workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix='album-files')
QUALITY = ('FLAC', 'Opus', 'MP3')
ECONOMY = ('Opus', 'MP3', 'FLAC')


def _position(f):
    disc, number = f.get('disc'), f.get('n')
    if all(type(v) is int and v > 0 for v in (disc, number)):
        return disc, number


def pair_issue(a, b):
    if mastering(a) != mastering(b):
        return 'mastering-conflict'
    for field in ('groupId', 'artistId'):
        if a.get(field) and b.get(field) and a[field] != b[field]:
            return field + '-conflict'
    durations = a.get('seconds'), b.get('seconds')
    if not all(type(v) in (float, int) and math.isfinite(v) and v > 0 for v in durations):
        return 'unknown-duration'
    if abs(durations[0] - durations[1]) > 2:
        return 'duration-conflict'
    identified = False
    for field in ('trackid', 'recording'):
        if a.get(field) and b.get(field):
            if a[field] != b[field]:
                return field + '-conflict'
            identified = True
    if a.get('fp') and b.get('fp'):
        state, _ = catalog.compare_pair(a, b)
        if state == 'ok':
            return None
        if state != 'missing':
            return 'audio-' + state
    return None if identified else 'unverified'


def partitions(files):
    buckets = defaultdict(list)
    positions = defaultdict(set)
    for f in files:
        pos = _position(f)
        release = f.get('release')
        if f.get('codec') not in QUALITY:
            yield (f,), 'unsupported-format'
            continue
        if not release or not pos:
            yield (f,), 'unknown-edition' if not release else 'unknown-position'
            continue
        buckets[release, pos].append(f)
        if f.get('trackid'):
            positions[f['trackid']].add((release, pos))
    for variants in buckets.values():
        reason = None
        if any(f.get('trackid') and len(positions[f['trackid']]) > 1 for f in variants):
            reason = 'ambiguous-track'
        elif len({f['codec'] for f in variants}) != len(variants):
            reason = 'duplicate-format'
        else:
            # At most three formats. A~B and B~C do not establish A~C.
            for a, b in combinations(variants, 2):
                reason = pair_issue(a, b)
                if reason:
                    break
        if reason:
            for f in variants:
                yield (f,), reason
        else:
            yield tuple(variants), None


def _readable(f):
    try:
        return os.access(catalog.checked(f), os.R_OK)
    except (ValueError, RuntimeError, OSError):
        return False


class Sources:
    @classmethod
    def for_files(cls, index, anchors):
        """Shared collection only. Include complete positions and cross-release ID conflicts."""
        anchors = set(anchors)
        wanted = {(index[k].get('release'), index[k].get('disc'), index[k].get('n'))
                  for k in anchors if k in index and index[k].get('release')}
        related = {k:f for k,f in index.items() if k in anchors or
                   (f.get('release'), f.get('disc'), f.get('n')) in wanted}
        # A conflicting ID can be carried by a sibling codec, not the anchor.
        ids = {f['trackid'] for f in related.values() if f.get('trackid')}
        if ids:
            related.update((k,f) for k,f in index.items() if f.get('trackid') in ids)
        return cls(related, available=related)

    def __init__(self, index, *, available):
        allowed = set(available)
        self._files = {}
        for fid, f in index.items():
            if fid not in allowed or fid != f['id'] or f['codec'] not in QUALITY:
                continue
            if (f['root'] not in ('archive', 'library') or
                    catalog.key(f['root'] + '/' + f['rel']) != fid or
                    Path(f['rel']).suffix.lower() != '.' + f['codec'].lower()):
                continue
            # A reindex at the same path must not update this decision's stamp.
            self._files[fid] = dict(f, stamp=list(f['stamp']))
        self._groups = {}
        self._anchors = []
        for variants, reason in partitions(self._files.values()):
            ids = tuple(sorted(f['id'] for f in variants))
            self._anchors.append(ids[0])
            for fid in ids:
                self._groups[fid] = ids, reason

    def verified_ids(self, anchor):
        return self._groups.get(anchor, ((anchor,), None))[0]

    def select(self, anchor, *, explicit=None, preferred=None, compatible=QUALITY,
               economy=False):
        """Return authorized IDs and decision codes, never paths or credentials.

        compatible contains codec names accepted directly by the output.
        Pass explicit=anchor for a saved playlist or a locked manual choice.
        A preferred codec is a soft preference. No transcoding is attempted.
        """
        ids, issue = self._groups.get(anchor, ((), None))
        order = ECONOMY if economy else QUALITY
        if preferred is not None:
            if preferred not in QUALITY:
                raise ValueError('Format préféré inconnu.')
            order = (preferred,) + tuple(c for c in order if c != preferred)
        supported = set(compatible)
        candidates = sorted(ids, key=lambda fid: order.index(self._files[fid]['codec']))
        result = dict(selectedFileId=None, reason='unavailable', issue=issue, sources=[])
        if not ids or (explicit is not None and explicit not in ids):
            return result
        skipped = None
        for fid in candidates:
            f = self._files[fid]
            codec = f['codec']
            problem = None
            if codec not in supported:
                problem = 'incompatible'
            elif not _readable(f):
                problem = 'unavailable'
            result['sources'].append(dict(fileId=fid, codec=codec, reason=problem))
            if explicit is not None and fid != explicit:
                continue
            if problem:
                skipped = skipped or problem
                continue
            if result['selectedFileId'] is None:
                if explicit is not None:
                    reason = 'explicit'
                elif skipped:
                    reason = 'fallback-' + skipped
                elif preferred and codec != preferred:
                    reason = 'fallback-absent'
                elif preferred:
                    reason = 'preferred'
                else:
                    reason = 'economy' if economy else 'quality'
                result.update(selectedFileId=fid, reason=reason)
        if result['selectedFileId'] is None:
            result['reason'] = skipped or 'unavailable'
        return result

    def album_choices(self, anchors):
        """One live check per variant. No cached permissions between requests."""
        representatives={}
        for fid in anchors:
            ids,_=self._groups.get(fid,((fid,),None))
            representatives.setdefault(ids,fid)
        choices={}
        groups=list(representatives)
        # Limit the queue shared between simultaneous album opens, even for box sets.
        with performance.measure('disk'):
            for start in range(0,len(groups),8):
                batch=groups[start:start+8]
                keys=[representatives[ids] for ids in batch]
                results=map(self.select,keys) if len(keys)==1 else _album_workers.map(self.select,keys)
                for ids,decision in zip(batch,results):
                    for fid in ids:
                        choices[fid]=decision
        return choices

    def selections(self, *, compatible=QUALITY, economy=False):
        """One decision per occurrence, including blocked occurrences."""
        supported = frozenset(compatible)
        return [self.select(fid, compatible=supported, economy=economy) for fid in self._anchors]

    def tracks(self, *, compatible=QUALITY, economy=False):
        """Playlist candidates from the selected files only, without merging tags."""
        from playlist_catalog import _track
        rows = []
        for decision in self.selections(compatible=compatible, economy=economy):
            fid = decision['selectedFileId']
            if fid is not None:
                item = _track(self._files[fid])
                if item:
                    rows.append(item)
        return rows


def playback_sources(tracks, index):
    # Preserve playlist IDs for scoring and pagination. Resolve only the requested
    # page, using the same edition and audio checks as an album opened directly.
    sources = Sources.for_files(index, (t['fileId'] for t in tracks))
    cache = {}
    for track in tracks:
        if track['fileId'] in cache:
            track['files'] = cache[track['fileId']]
            continue
        decision = sources.select(track['fileId'])
        variants = []
        for source in decision['sources']:
            if source['reason']:
                continue
            fid = source['fileId']
            f = index[fid]
            variants.append(dict(id=fid, codec=f['codec'], root=f['root'],
                                 seconds=f['seconds'], kbps=f.get('kbps'),
                                 automatic=fid == decision['selectedFileId']))
        track['files'] = cache[track['fileId']] = variants
