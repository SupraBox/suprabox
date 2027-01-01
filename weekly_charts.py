"""Public weekly snapshots. Preferences and scores stay outside this shared cache."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import re
import unicodedata
import module_policy
import community as c


def listenbrainz():
    data = c.remote('lb', 'https://api.listenbrainz.org/1/stats/sitewide/release-groups',
                    params={'range': 'week', 'count': 100})['payload']
    monday = datetime.fromtimestamp(data['from_ts'], timezone.utc).date()
    albums = [dict(rank=i, artist=g['artist_name'], title=g['release_group_name'],
                   musicbrainzId=g.get('release_group_mbid'))
              for i, g in enumerate(data['release_groups'], 1)]
    return dict(provider='ListenBrainz', country='GLOBAL', week=monday.strftime('%G-W%V'), albums=albums)


def label(value, limit=300):
    if not isinstance(value, str) or not 0 < len(value.strip()) <= limit or any(
            unicodedata.category(ch) == 'Cc' for ch in value.strip()):
        raise ValueError('Libellé invalide')
    return value.strip()


def cover_url(source,path):
    digest=hashlib.sha256(path.encode()).hexdigest()
    return '/discover/art/'+source+'/'+digest


def save(chart, internal=False):
    source = 'listenbrainz' if internal else 'plugin.' + label(chart['id'], 80)
    if not re.fullmatch(r'[a-zA-Z0-9._-]+', source):
        raise ValueError('Source invalide')
    week = chart['week']
    if not re.fullmatch(r'[0-9]{4}-W[0-9]{2}', week):
        raise ValueError('Semaine invalide')
    monday = date.fromisocalendar(int(week[:4]), int(week[-2:]), 1)
    if monday > date.today():
        raise ValueError('Semaine future')
    provider = label(chart['provider'], 100)
    country = label(chart['country'], 32).upper()
    rows = []
    ranks = set()
    if not isinstance(chart['albums'], list) or not 1 <= len(chart['albums']) <= 1000:
        raise ValueError('Classement vide ou trop long')
    for item in chart['albums']:
        rank, previous = item['rank'], item.get('previousRank')
        for n in [rank] + ([] if previous is None else [previous]):
            if type(n) is not int or not 1 <= n <= 100000:
                raise ValueError('Rang invalide')
        if rank in ranks:
            raise ValueError('Rang déjà utilisé')
        ranks.add(rank)
        gid = item.get('musicbrainzId')
        if gid is not None:
            if not re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', gid):
                raise ValueError('Groupe invalide')
            gid = gid.lower()
        rows.append(dict(rank=rank, previous=previous, title=label(item['title']),
                         artist=label(item['artist']), gid=gid, provider=provider, source=source,
                         cover=f'https://coverartarchive.org/release-group/{gid}/front-250' if gid else None))
        if not internal and item.get('coverPath'):
            rows[-1]['cover']=cover_url(source,item['coverPath'])
    key = 'weekly:' + source + ':' + monday.strftime('%G-%V')
    c.store(key, dict(provider=provider, country=country, albums=sorted(rows, key=lambda r:r['rank'])))


def refresh(warn):
    if not module_policy.enabled('discovery'):
        return
    try:
        if module_policy.enabled('listenbrainz'):
            save(listenbrainz(), internal=True)
    except Exception:
        warn('ListenBrainz')
    try:
        import extensions
        for chart in extensions.charts():
            if not module_policy.enabled('discovery'):
                return
            try:
                save(chart)
            except Exception:
                warn('Classement externe invalide')
    except Exception:
        warn('Extensions')


def sources(include_hidden=False):
    result = {}
    listen = module_policy.enabled('listenbrainz')
    keys = [k for k in c.cache.copy() if k.startswith(('weekly:', 'chart:'))]
    for key in sorted(keys, reverse=True):
        value = c.get(key)
        if not value:
            continue
        if key.startswith('weekly:'):
            _, source, week = key.split(':')
            if not include_hidden and (c.get('chart-hidden:'+source) or (source == 'listenbrainz' and not listen)):
                continue
            name, country = value['provider'], value['country']
        elif re.fullmatch(r'chart:\d{4}-\d{2}', key):
            source, week, name, country = 'archive', key[6:], 'Archives', 'FR'
        else:
            continue
        result.setdefault(source, dict(id=source, name=name, country=country, weeks=[]))['weeks'].append(week)
    return sorted(result.values(), key=lambda s:(s['id']=='archive', s['id']!='listenbrainz', s['id']))


def snapshot(source, week):
    if source == 'archive':
        return [dict(row, source=source, provider='Archives', cover=None)
                for row in c.get('chart:'+week) or []]
    return (c.get('weekly:'+source+':'+week) or {}).get('albums', [])


def listing(source, week):
    rows = snapshot(source['id'], week)
    if source['id'] == 'archive' or not rows:
        return rows
    prior = (date.fromisocalendar(int(week[:4]), int(week[-2:]), 1)-timedelta(days=7)).strftime('%G-%V')
    previous, best = {}, {}
    def identity(row):
        return row['gid'] or (row['artist'].casefold(), row['title'].casefold())
    for w in source['weeks']:
        if w > week:
            continue
        for row in snapshot(source['id'], w):
            key = identity(row)
            best[key] = min(best.get(key, row['rank']), row['rank'])
            if w == prior:
                previous[key] = row['rank']
    result = []
    for row in rows:
        key = identity(row)
        before = row['previous'] or previous.get(key)
        result.append(dict(row, previous=before, new=bool(previous) and not before,
                           best=min(best[key], before or row['rank'])))
    return result
