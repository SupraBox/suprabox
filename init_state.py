"""One-shot setup for the dedicated state mount. Never traverse its contents."""
import os
from pathlib import Path
import stat


def prepare(path, uid, gid):
    if not all(0 < n < 2**32 - 1 for n in (uid, gid)):
        raise ValueError("PUID et PGID doivent être des identifiants non nuls")
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not path.is_mount():
        raise ValueError("Montage /state absent")
    if os.statvfs(path).f_flag & os.ST_RDONLY:
        raise ValueError("Montage /state en lecture seule")
    mode = stat.S_IMODE(info.st_mode)
    owner = (info.st_uid, info.st_gid)
    if owner == (uid, gid) and mode & 0o700 == 0o700:
        print(f"/state déjà accessible à {uid}:{gid}")
        return
    # Only an empty dedicated directory may change ownership. Never migrate
    # databases or follow links based on an untrusted bind-mount path.
    try:
        populated = any(path.iterdir())
    except PermissionError as error:
        raise ValueError(f"/state appartient à {owner[0]}:{owner[1]}, accès refusé pour l’initialisation vers {uid}:{gid}") from error
    if populated:
        raise ValueError("/state non vide. Vérifier STATE_PATH et conserver les PUID/PGID d'origine.")
    if owner != (uid, gid):
        os.chown(path, uid, gid, follow_symlinks=False)
    os.chmod(path, 0o750)
    print(f"/state initialisé pour {uid}:{gid} (0750)")


if __name__ == "__main__":
    try:
        prepare(Path("/state"), int(os.environ["PUID"]), int(os.environ["PGID"]))
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"Initialisation de /state impossible ({error}). Vérifier le montage et les droits sur l’hôte.")
