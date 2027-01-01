"""Persistent local identities, independent of path keys and display associations.

catalog.json owns the identity map and its file snapshot in one atomic replace.
Only the index writer calls build(). Neither a UUID nor an alias grants access.

HTTP contract (additive, existing id/fileId values keep their original meaning):
- /collection lists albumId, albumIds, editionIds, referenceEditionId,
  occurrenceCount, recommendedAction. A legacy comparison card can represent
  several independent albums. The reference is metadata priority only.
- /collection/album/<id> adds occurrences and the four IDs to each file.
  A selectedVariantId is nullable. All opaque IDs work with ?locate= and
  the detail GET. Never use these aliases for writes or raw media access.
- playable(snapshot, available=...) is a local read projection for trusted
  adapters. Consumers supply exact authorized file IDs, not account names.
"""
from collections import defaultdict
from pathlib import PurePosixPath
from uuid import uuid4

import catalog
from source_selection import pair_issue, partitions, QUALITY, Sources
from library_editions import mastering

FIELDS = ('albumId', 'editionId', 'occurrenceId', 'variantId')


def _edition(f):
    if f.get('release'):
        return ('release', f['release'], mastering(f))
    # No release ID: don't join folders or roots on artist and title alone.
    return ('folder', f['root'], str(PurePosixPath(f['rel']).parent),
            f.get('artist'), f.get('album'), mastering(f))


def _position(f):
    if f.get('release') and f.get('disc', 0) > 0 and f.get('n', 0) > 0:
        return _edition(f), f['disc'], f['n']


def _physical(f):
    # Rename changes ctime. Size, mtime and inode must all survive.
    stamp = f.get('stamp', ())
    if len(stamp) >= 3 and stamp[2]:
        return f['root'], f.get('codec'), *stamp[:3]


def _audio(f):
    # fp is the exact stream cache key, not fuzzy fingerprint similarity.
    if f.get('fp'):
        return f['root'], f['codec'], f['fp']


def _index(files, key):
    groups = defaultdict(list)
    for fid, f in files.items():
        value = key(f)
        if value is not None:
            groups[value].append(fid)
    return groups


def _variants(old, files, moved):
    matches = {}
    taken = set()
    for fid, prior in moved.items():
        if fid in files and prior in old and prior not in taken and old[prior]['codec'] == files[fid]['codec']:
            matches[fid] = prior
            taken.add(prior)
    for key in (lambda f: f['id'], _physical, _audio):
        before, after = _index(old, key), _index(files, key)
        for value in before.keys() & after.keys():
            if len(before[value]) != 1 or len(after[value]) != 1:
                continue
            prior, fid = before[value][0], after[value][0]
            a, b = old[prior], files[fid]
            if fid in matches or prior in taken or a.get('codec') != b.get('codec'):
                continue
            if a.get('fp') and b.get('fp') and a['fp'] != b['fp']:
                continue
            if (a['stamp'] != b['stamp'] and not (_physical(a) and _physical(a) == _physical(b))
                    and not (_audio(a) and _audio(a) == _audio(b))):
                continue
            matches[fid] = prior
            taken.add(prior)
    return matches


def _allocate(groups, candidates):
    """Reuse only unambiguous one-to-one history, never assign an ID twice."""
    owners = defaultdict(set)
    for key, ids in candidates.items():
        for uid in ids:
            owners[uid].add(key)
    for key, members in groups.items():
        ids = candidates[key]
        uid = next(iter(ids)) if len(ids) == 1 else None
        if not uid or len(owners[uid]) != 1:
            uid = uuid4().hex
        for fid in members:
            yield fid, uid


def _same_track(a, b):
    # Across a codec replacement, require a stable position AND positive ID evidence.
    return (any(a.get(k) and a[k] == b.get(k) for k in ('recording', 'trackid'))
            and pair_issue(a, b) is None)


def _affected(files, previous, moved):
    """Only for in-place tag updates. Expand to whole editions and shared track IDs."""
    old=previous['files']
    if (not moved or any(fid!=prior for fid,prior in moved.items()) or old.keys()!=files.keys()
            or previous.get('identities',{}).keys()!=old.keys() or not moved.keys()<=files.keys()):
        return None
    changed=set(moved)
    for fid,row in files.items():
        if fid not in changed and row is not old[fid]:
            return None
        if fid in changed and row['codec']!=old[fid]['codec']:
            return None
    # Positions can be ambiguous across releases when the same release-track ID
    # occurs twice. Include both sides of any split or merge, transitively.
    for _ in range(8):
        releases=set()
        tracks=set()
        for fid in changed:
            for row in (old[fid],files[fid]):
                if not row.get('release'):
                    return None
                releases.add(row['release'])
                if row.get('trackid'):
                    tracks.add(row['trackid'])
        more={fid for fid,row in files.items() if fid not in changed and
              (row.get('release') in releases or row.get('trackid') in tracks)}
        if not more:
            return changed
        changed.update(more)
        if len(changed)*2>len(files):
            return None


def build(snapshot, cards, previous, moved=None):
    files=snapshot['files']
    affected=_affected(files,previous,moved)
    if affected is None:
        _build_ids(snapshot,previous,moved)
    else:
        subset={'files':{k:v for k,v in files.items() if k in affected}}
        prior={k:{i:v for i,v in previous[k].items() if i in affected}
               for k in ('files','identities')}
        _build_ids(subset,prior,moved)
        snapshot['identities']={**previous['identities'],**subset['identities']}
        snapshot['variantAliases']=dict(previous.get('variantAliases',{}))
    _attach(cards,snapshot['identities'])


def _build_ids(snapshot,previous,moved=None):
    """Attach public IDs to card copies. Never mutate the previous file records."""
    history = previous.get('identities', {})
    old = {k:f for k,f in previous['files'].items() if k in history}
    files = snapshot['files']
    matches = _variants(old, files, moved or {})
    ids = {fid:dict(variantId=history[matches[fid]]['variantId'] if fid in matches else uuid4().hex)
           for fid in files}
    editions = _index(files, _edition)
    old_editions = _index(old, _edition)
    for field in ('albumId', 'editionId'):
        candidates = defaultdict(set)
        for key, members in editions.items():
            prior = old_editions.get(key, [])
            if not prior and key[0] == 'folder':
                prior = [matches[fid] for fid in members if fid in matches and not old[matches[fid]].get('release')]
            candidates[key].update(history[k][field] for k in prior)
        for fid, uid in _allocate(editions, candidates):
            ids[fid][field] = uid

    prior_positions = _index(old, _position)
    occurrences, candidates = {}, defaultdict(set)
    for rows, reason in partitions(files.values()):
        key = rows[0]['id']
        occurrences[key] = [f['id'] for f in rows]
        for f in rows:
            fid = f['id']
            prior = matches.get(fid)
            ids[fid]['matchIssue'] = reason
            if prior and history[prior]['editionId'] == ids[fid]['editionId'] and (
                    old[prior].get('disc'), old[prior].get('n')) == (f.get('disc'), f.get('n')):
                candidates[key].add(history[prior]['occurrenceId'])
        if not candidates[key] and not reason:
            prior = prior_positions.get(_position(rows[0]), [])
            if prior and all(old[k]['codec'] != f['codec'] and not history[k]['matchIssue']
                             and _same_track(old[k], f) for k in prior for f in rows):
                candidates[key].update(history[k]['occurrenceId'] for k in prior)
    for fid, uid in _allocate(occurrences, candidates):
        ids[fid]['occurrenceId'] = uid

    aliases = dict(previous.get('variantAliases', {}))
    for fid, prior in matches.items():
        if prior != fid:
            aliases[prior] = ids[fid]['variantId']
    live = {row['variantId'] for row in ids.values()}
    snapshot['variantAliases'] = {k:v for k,v in aliases.items() if k not in files and v in live}
    snapshot['identities'] = ids


def _attach(cards,ids):
    for card in cards.values():
        rows = card.get('files')
        if not rows:
            continue
        for f in rows:
            f.update(ids[f['id']])
        reference = min(rows, key=_priority)
        card.update(albumId=reference['albumId'], referenceEditionId=reference['editionId'],
                    albumIds=sorted({f['albumId'] for f in rows}),
                    editionIds=sorted({f['editionId'] for f in rows}),
                    occurrenceCount=len({f['occurrenceId'] for f in rows}))
        card['recommendedAction'] = recommendation(card)


def _priority(f):
    return (0 if f['root']=='archive' and f['codec']=='FLAC' else 1,
            QUALITY.index(f['codec']) if f['codec'] in QUALITY else len(QUALITY),
            f['disc'], f['n'], f['variantId'])


def recommendation(card):
    if len(card['editionIds']) > 1 or any(f['matchIssue'] for f in card['files']):
        return 'compare'
    if card['editionInfo']['incomplete']:
        return 'complete' if card['flac'] and not card['positionIssue'] else 'inspect'
    if card.get('issue') and not (card.get('evidence') or {}).get('shortOnly'):
        return 'inspect'
    if (card.get('evidence') or {}).get('titleMismatches'):
        return 'harmonize'
    return 'keep'


def detail(card, decisions):
    """No paths, stamps or credentials. Playback and metadata priorities differ."""
    groups = defaultdict(list)
    for f in card['files']:
        groups[f['occurrenceId']].append(f)
    result = []
    for uid, rows in groups.items():
        ref = min(rows, key=_priority)
        selected = decisions.get(ref['id'], {}).get('selectedFileId')
        result.append(dict(occurrenceId=uid, albumId=ref['albumId'], editionId=ref['editionId'],
                           disc=ref['disc'], n=ref['n'], title=ref['title'],
                           referenceVariantId=ref['variantId'], matchIssue=ref['matchIssue'],
                           selectedVariantId=next((f['variantId'] for f in rows if f['id']==selected), None),
                           variants=[dict(variantId=f['variantId'], fileId=f['id'], codec=f['codec'],
                                          root=f['root']) for f in sorted(rows,key=_priority)]))
    return result


def locate(cards, snapshot, value):
    value = snapshot.get('variantAliases', {}).get(value, value)
    hits = [a['id'] for a in cards.values() if a['id']==value or any(
        f['id']==value or any(f.get(field)==value for field in FIELDS) for f in a['files'])]
    return hits[0] if len(hits)==1 else None


def playable(snapshot, *, available, compatible=QUALITY, economy=False):
    """Yield one authorized playable source per occurrence. Recheck at stream start.

    Do not repartition a filtered subset: hiding a duplicate must not turn
    ambiguous files into alternatives. No paths or credentials in the projection.
    """
    groups = defaultdict(dict)
    allowed = set(available)
    for fid, row in snapshot['identities'].items():
        if fid in allowed:
            groups[row['occurrenceId']][fid] = snapshot['files'][fid]
    for rows in groups.values():
        sources = Sources(rows, available=rows)
        result = sources.select(next(iter(rows)), compatible=compatible, economy=economy)
        fid = result['selectedFileId']
        if fid is None:
            continue
        row = snapshot['identities'][fid]
        f = rows[fid]
        yield dict(row, fileId=fid, codec=f['codec'], disc=f['disc'], n=f['n'],
                   title=f['title'], artist=f['artist'], reason=result['reason'])
