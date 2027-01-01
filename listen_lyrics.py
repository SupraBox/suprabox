"""Read timed text beside or inside an already authorised playback file."""
import os
import re
import stat

import mutagen
from mutagen.id3 import ID3

from flask import jsonify

LIMIT = 256 * 1024
STAMP = re.compile(r'\[([0-9]{1,3}):([0-5][0-9])(?:[.:]([0-9]{1,3}))?\]')
OFFSET = re.compile(r'\[offset:\s*([+-]?[0-9]{1,7})\]', re.I)


def parse(text):
    rows = []
    offset = expanded = 0
    for line in text.splitlines():
        line = line.strip()
        shift = OFFSET.fullmatch(line)
        if shift:
            offset = int(shift[1])
            continue
        stamps = []
        end = 0
        while match := STAMP.match(line, end):
            stamps.append((int(match[1])*60 + int(match[2]))*1000 +
                          int((match[3] or '').ljust(3, '0')))
            end = match.end()
        if stamps:
            words = line[end:].strip()
            expanded += len(words)*len(stamps)
            if len(rows)+len(stamps)>4096 or len(words)>2048 or expanded>LIMIT:
                return []
            rows.extend((ms, words) for ms in stamps)
    # Positive LRC offset advances the display. Keep simultaneous lines in file order.
    return [dict(ms=max(0, ms-offset), text=words) for ms,words in sorted(rows,key=lambda x:x[0])]


def embedded(audio):
    """Read LRC text only, including the TXXX fields written by MP3 delivery."""
    try:
        if audio.suffix.lower()=='.mp3':
            tags = ID3(audio)
            values = [text for field in tags.getall('TXXX')
                      if field.desc.upper()=='SYNCEDLYRICS' for text in field.text]
            values.extend(field.text for field in tags.getall('USLT'))
        elif audio.suffix.lower() in ('.flac','.opus'):
            tags = mutagen.File(audio)
            if not tags:
                return []
            values = tags.get('syncedlyrics',[]) + tags.get('lyrics',[])
        else:
            return []
        for value in values:
            if isinstance(value,str) and len(value)<=LIMIT and len(value.encode('utf-8'))<=LIMIT:
                lines = parse(value.lstrip('\ufeff'))
                if lines:
                    return lines
    except (mutagen.MutagenError, OSError, ValueError):
        pass
    return []


def response(audio):
    headers = {'Cache-Control':'private, no-store'}
    path = audio.with_suffix('.lrc')
    try:
        if path.resolve(strict=True)==path and stat.S_ISREG(path.lstat().st_mode):
            with open(path,'rb',opener=lambda p,f: os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as src:
                info = os.fstat(src.fileno())
                if stat.S_ISREG(info.st_mode) and info.st_nlink==1 and info.st_size<=LIMIT:
                    data = src.read(LIMIT+1)
                    if len(data)==info.st_size:
                        lines = parse(data.decode('utf-8-sig'))
                        if lines:
                            return jsonify(lines=lines),200,headers
    except (OSError, RuntimeError, UnicodeError):
        pass
    lines = embedded(audio)
    if lines:
        return jsonify(lines=lines),200,headers
    return '',204,headers
