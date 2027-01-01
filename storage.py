"""Read-only filesystem counters for known container mounts. No directory walk."""
import os
import time
import stat as modes
from pathlib import Path
import pipeline as m


def mounts():
    yield m.INBOX, 'Entrée FLAC et ZIP'
    yield m.ARCHIVE, 'Archives FLAC'
    yield m.LIBRARY, 'Bibliothèque Jellyfin'
    if m.TARGET == 'lidarr':
        yield m.EXPORT, 'Export Lidarr'
    if m.bulk()!=m.STATE:
        yield m.STATE, 'Bases et index'
        yield m.bulk(), 'Préparations, sauvegardes et corbeille'
    else:
        yield m.STATE, 'Données, préparations et corbeille'
    yield Path('/tmp'), 'Fichiers temporaires'


def measure(path):
    stat = path.stat()
    fs = os.statvfs(path)
    unit = fs.f_frsize or fs.f_bsize
    total = fs.f_blocks * unit
    if total <= 0:
        raise ValueError()
    free = min(total, max(0, fs.f_bfree * unit))
    available = min(free, max(0, fs.f_bavail * unit))
    used = total - free
    identity = (stat.st_dev, getattr(fs, 'f_fsid', None), total)
    readonly = bool(fs.f_flag & os.ST_RDONLY)
    readable = os.access(path, os.R_OK | os.X_OK)
    writable = not readonly and os.access(path, os.W_OK | os.X_OK)
    try:
        attrs = os.listxattr(path)
        acl = 'system.posix_acl_access' in attrs
        inherit = 'system.posix_acl_default' in attrs
    except (AttributeError, OSError):
        acl = inherit = None
    permissions = dict(uid=stat.st_uid, gid=stat.st_gid,
                       mode=format(modes.S_IMODE(stat.st_mode), '04o'),
                       readonly=readonly, readable=readable, writable=writable,
                       acl=acl, inherit=inherit)
    return identity, permissions, dict(total=total, used=used, available=available,
                                  reserved=free-available, percent=round(100*used/total, 1))


def report(index):
    indexed = {}
    if index.get('time'):
        indexed = {'/archive':0, '/library':0}
        for item in index['files'].values():
            key = '/'+item['root']
            if key in indexed:
                indexed[key] += item['stamp'][0]
    groups, unavailable = {}, []
    for path, label in mounts():
        item = dict(path=str(path), label=label, indexed=indexed.get(str(path)))
        try:
            key, rights, values = measure(path)
        except PermissionError:
            unavailable.append(dict(item, reason='Accès refusé par le système'))
            continue
        except (OSError, ValueError):
            unavailable.append(item)
            continue
        item['permissions'] = rights
        item['access'] = ('Accès limité' if not rights['readable'] else
                          'Lecture et écriture' if rights['writable'] else 'Lecture seule')
        groups.setdefault(key, dict(**values, mounts=[]))['mounts'].append(item)
    account = dict(uid=os.geteuid(), gid=os.getegid(),
                   groups=sorted(set(os.getgroups()) - {os.getegid()}))
    return dict(account=account, volumes=list(groups.values()), unavailable=unavailable,
                measured=int(time.time()), indexedAt=index.get('time'))
