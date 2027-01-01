"""Read-only mirror resolution in an authenticated Flask request, outside the session lock."""
from flask import abort

import queue_resume


def resolve(files):
    """Resolve the entire queue or fail. A different variant never replaces a missing anchor."""
    if not isinstance(files, list) or not 1 <= len(files) <= 500:
        abort(409)
    queue = []
    for position, fid in enumerate(files):
        if not isinstance(fid, str) or not queue_resume._FILE.fullmatch(fid):
            abort(409)
        queue.append(dict(occurrenceId=str(position), fileId=fid))

    restored = queue_resume._reload(dict(
        action='reload', revision=None, currentId='0', positionMs=0, queue=queue,
        variants=[entry['occurrenceId'] for entry in queue],
    )).get_json()
    rows = restored['queue']
    if restored['unavailable'] or len(rows) != len(queue):
        abort(409)
    result = []
    for expected, row in zip(queue, rows):
        if any(row.get(key) != value for key, value in expected.items()):
            abort(409)
        # Restricted scopes deliberately omit variants. Never expand them locally.
        result.append(dict(fileId=row['fileId'], title=row['title'], artist=row['artist'],album=row['album'],
                           durationMs=row['durationMs'], codec=row['codec'], files=row.get('files', [])))
    return result
