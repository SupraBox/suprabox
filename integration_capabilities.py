"""Capabilities advertised by the registry for locally mounted audio.

Stable codes, in display order:

* play     — read audio from either the archive or the library.
* analyze  — analyze readable audio and persist results in application state.
* reencode — encode archive originals into the library, with staging in state.
* organize — move files within at least one readable and writable volume.
* restore  — restore local maintenance copies to at least one such volume.

These are availability hints, not authorization. A code means at least one
eligible scope exists. Check every affected volume, the user's permissions,
the selected files and the journal again before applying a change. State is
assumed readable. No Jellyfin connection or remote filesystem is implied.
"""


def local_capabilities(*, archive_read: bool, archive_write: bool,
                       library_read: bool, library_write: bool,
                       state_write: bool) -> list[str]:
    """Return a fresh list. Only explicit True values grant access."""
    if archive_read is not True and library_read is not True:
        return []

    codes = ['play']
    if state_write is not True:
        return codes

    codes.append('analyze')
    archive_rw = archive_read is True and archive_write is True
    library_rw = library_read is True and library_write is True
    if archive_read is True and library_rw:
        codes.append('reencode')
    if archive_rw or library_rw:
        codes.extend(('organize', 'restore'))
    return codes
