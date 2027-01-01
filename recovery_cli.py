"""Local offline maintenance command. Never expose these paths through Flask."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import stat

from cryptography.fernet import Fernet

import backup_bundle as backup
import isolated_restore as recovery


def _key(path):
    info = path.lstat()
    backup.require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                   and not info.st_mode & 0o077 and info.st_nlink == 1 and info.st_size <= 128)
    return path.read_bytes().strip()


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest='action', required=True)
    commands.add_parser('keygen').add_argument('key', type=Path)
    for action in ('preview','create','inspect','check','restore','rollback','abandon','current'):
        parser = commands.add_parser(action)
        if action in ('preview','create','inspect','check','restore'):
            parser.add_argument('bundle', type=Path)
        if action in ('create','inspect','check','restore'):
            parser.add_argument('--key', required=True, type=Path)
        if action in ('preview','create'):
            parser.add_argument('--state', type=Path, required=True)
            for name in sorted(backup.MEDIA):
                parser.add_argument('--'+name, type=Path, required=name in ('library','archive','inbox'))
            parser.add_argument('--include-media', action='store_true')
        if action in ('check','restore','rollback','abandon','current'):
            parser.add_argument('--target', type=Path, required=True)
        if action in ('restore','rollback','abandon'):
            parser.add_argument('--confirm-id', required=True)
    args = cli.parse_args(argv)
    action = args.action
    if action == 'keygen':
        fd = os.open(args.key, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, 'wb') as out:
            out.write(Fernet.generate_key())
            out.flush()
            os.fsync(out.fileno())
        return dict(created=True)
    if action in ('preview','create'):
        media = {name:getattr(args,name) for name in backup.MEDIA if getattr(args,name)}
        if action == 'preview':
            return backup.preview(args.state, media, args.bundle, include_media=args.include_media)
        backup.disjoint([p.resolve() for p in (args.state,*media.values(),args.bundle,args.key)])
        return backup.create(args.state, media, args.bundle, _key(args.key), include_media=args.include_media)
    if action == 'inspect':
        return backup.inspect(args.bundle, _key(args.key))
    if action == 'check':
        return recovery.preview(args.bundle, _key(args.key), args.target)
    if action == 'current':
        generation = recovery.current(args.target)
    elif action == 'restore':
        generation = recovery.restore(args.bundle, _key(args.key), args.target, confirm_id=args.confirm_id)
    else:
        operation = recovery.rollback if action == 'rollback' else recovery.abandon
        generation = operation(args.target, confirm_id=args.confirm_id)
    return dict(active=generation.name if generation else None)


if __name__ == '__main__':
    try:
        print(json.dumps(main(), indent=2))
    except BlockingIOError:
        raise SystemExit('Installation ou restauration en cours d’utilisation.') from None
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        raise SystemExit('Opération refusée. Vérifier la clé, les volumes, les droits et l’intégrité.') from None
