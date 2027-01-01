"""Portable manifests. The server never clones repositories or extracts files."""
import base64
import hashlib
import html
import io
import json
import re
import stat
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

import extensions as e

MAX = 192 * 1024
TYPES = ('html-chart','json-chart','wasm-chart','search-link')
MAX_ZIP = 320 * 1024
MAX_INPUT = 2 * 1024**2


def _unique(pairs):
    result = dict(pairs)
    e.require(len(result)==len(pairs))
    return result


def _reject(_):
    raise ValueError()


def _json(raw):
    try:
        return json.loads(raw.decode('utf-8'),object_pairs_hook=_unique,parse_constant=_reject)
    except RecursionError:
        raise ValueError() from None


def _url(obj):
    url = e.text(obj['url'],300)
    parts = urlsplit(url)
    e.require(url.startswith('https://') and url.isascii() and '#' not in url and
              '\\' not in url and ' ' not in url and parts.netloc==parts.hostname and
              not parts.path.startswith('//') and
              e._origin('https://'+parts.netloc)=='https://'+parts.netloc)
    # Browser links never pass through the server's DNS checks. Require a DNS
    # name, not a numeric address, and reject reserved local suffixes.
    suffix = parts.hostname.rsplit('.',1)[-1]
    e.require(not re.fullmatch(r'(?:[0-9]+|0x[0-9a-f]+)',suffix)
              and suffix not in ('local','localhost','internal'))
    template = obj['type']=='search-link'
    e.require(obj['type'] in TYPES and url.count('{q}')==int(template) and
              not re.search('[{}]',url.replace('{q}','')))
    if not template:
        e.require(parts.path or '?' not in url)
    return url


def _worker(encoded, raw=None):
    e.require(isinstance(encoded,str) and len(encoded)<=MAX and not re.search(r'\s',encoded))
    e.require(raw is None or (isinstance(raw,bytes) and 0<len(raw)<=MAX_INPUT))
    command = [sys.executable,'-I',str(Path(__file__).with_name('plugin_worker.py'))]
    if raw is None:
        command.append('--validate')
    payload = encoded.encode('ascii')+b'\n'+(raw or b'')
    try:
        output = subprocess.run(command,input=payload,stdout=subprocess.PIPE,timeout=6,
            stderr=subprocess.DEVNULL,env={'HOME':'/tmp'},check=True,close_fds=True).stdout
    except (OSError,subprocess.SubprocessError):
        raise ValueError() from None
    e.require(len(output)<=e.LIMIT)
    return output


def read(body):
    try:
        e.require(isinstance(body,dict) and ('zip' in body)!=('document' in body))
        if 'zip' in body:
            e.require(isinstance(body['zip'],str) and len(body['zip'])<=4*((MAX_ZIP+2)//3))
            data = base64.b64decode(body['zip'],validate=True)
            e.require(len(data)<=MAX_ZIP)
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                files = [f for f in archive.infolist() if re.fullmatch(
                    r'(?:[a-zA-Z0-9_-][a-zA-Z0-9._-]*/)?suprabox\.json',f.filename)]
                e.require(len(files)==1 and files[0].file_size<=MAX and
                          files[0].compress_type in (0,8) and not files[0].flag_bits & 1)
                entry = files[0]
                e.require(entry.orig_filename==entry.filename and
                          stat.S_IFMT(entry.external_attr>>16) in (0,stat.S_IFREG))
                with archive.open(entry) as stream:
                    raw = stream.read(MAX+1)
                    e.require(len(raw)==entry.file_size)
        else:
            e.require(isinstance(body['document'],str) and len(body['document'])<=MAX)
            raw = body['document'].encode('utf-8')
        e.require(len(raw)<=MAX)
        repo = body.get('repo','')
        e.require(isinstance(repo,str))
        e.require(not repo or re.fullmatch(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*',e.text(repo,150)))
        obj = _json(raw)
        e.require(isinstance(obj,dict))
        info = e.manifest(dict(obj,capabilities=['charts']))
        kind = obj['type']
        e.require(kind in TYPES)
        url = _url(obj)
        fields = {'api','id','name','version','type','url'}
        if kind=='html-chart':
            names = ('row','rank','artist','title','previousRank')
            fields.update(names,('country','count','edition'))
            e.require(all(re.fullmatch(r'[a-zA-Z0-9 _-]+',e.text(obj[k],60)) for k in names))
            e.require(len({obj[k] for k in names})==len(names))
            e.require(isinstance(obj['edition'],list) and len(obj['edition'])==3)
            for value in obj['edition']:
                e.text(value)
            e.require(type(obj['count']) is int and 1<=obj['count']<=200 and
                      re.fullmatch('[A-Z]{2}',obj['country']))
        if kind=='wasm-chart':
            fields.add('wasm')
            e.require(base64.b64decode(obj['wasm'],validate=True).startswith(b'\x00asm'))
        e.require(set(obj)==fields)
        if kind=='wasm-chart':
            e.require(e._slots.acquire(blocking=False))
            try:
                _worker(obj['wasm'])
            finally:
                e._slots.release()
        digest = hashlib.sha256(json.dumps([repo,obj],sort_keys=True).encode()).hexdigest()
        return dict(**info,kind=kind,url=url,repo=repo,digest=digest),obj
    except Exception:
        raise ValueError('Invalid package') from None


def parse(obj,raw):
    page = raw.decode('utf-8')
    a,b,c = map(re.escape,obj['edition'])
    date = re.search(a+r'([0-9]{4})'+b+r'([0-9]{1,2})'+c,html.unescape(page))
    e.require(date)
    blocks = page.split('<div class="'+obj['row']+'">',201)[1:]
    e.require(len(blocks)==obj['count'])
    rows = []
    for i,block in enumerate(blocks,1):
        def field(key):
            marker = '<div class="'+obj[key]+'">'
            if key=='previousRank' and marker not in block:
                return ''
            e.require(block.count(marker)==1)
            value,end,_ = block.partition(marker)[2].partition('</div>')
            e.require(end and len(value)<=8192)
            if key=='previousRank':
                # A single ordinal in strong markup may precede a text caption.
                # Never extract just the first number from a range or a second rank.
                ordinal=re.fullmatch(r'<strong>([0-9]{1,4})(?:<sup>(?:er|e)</sup>)?</strong>[^0-9<>]*',
                                     html.unescape(value).strip())
                if ordinal:
                    return ordinal[1]
            return html.unescape(re.sub('<[^>]{0,512}>','',value)).strip()
        rank = field('rank')
        e.require(re.fullmatch('[0-9]{1,3}',rank) and int(rank)==i)
        previous = field('previousRank')
        prev = re.fullmatch('[0-9]{1,4}',previous)
        e.require(int(prev[0])<=obj['count'] if prev else not re.search('[0-9]',previous))
        rows.append(dict(rank=i,artist=field('artist'),title=field('title'),
                         previousRank=(int(prev[0]) or None) if prev else None))
    return dict(country=obj['country'],week=f'{date[1]}-W{int(date[2]):02d}',albums=rows)


def fetch(obj):
    _url(obj)
    if obj['type']=='search-link':
        return None
    parts = urlsplit(obj['url'])
    origin = 'https://'+parts.netloc
    path = obj['url'][len(origin):] or '/'
    e.require(path.startswith('/') and not path.startswith('//'))
    e.require(e._slots.acquire(blocking=False))
    try:
        raw = e._fetch(origin,path,None,time.monotonic()+15)
        e.require(isinstance(raw,bytes) and 0<len(raw)<=MAX_INPUT)
        if obj['type']=='html-chart':
            result = parse(obj,raw)
        elif obj['type']=='wasm-chart':
            result = _json(_worker(obj['wasm'],raw))
        else:
            e.require(len(raw)<=e.LIMIT)
            result = _json(raw)
        e.require(isinstance(result,dict) and {'country','week','albums'}<=result.keys()<=
                  {'country','week','albums','id','provider'})
        if 'id' in result:
            e.identifier(result['id'])
        if 'provider' in result:
            e.text(result['provider'])
        e.require(isinstance(result['albums'],list) and 1<=len(result['albums'])<=200)
        for row in result['albums']:
            e.require(isinstance(row,dict) and {'rank','artist','title'}<=row.keys()<=
                      {'rank','artist','title','previousRank','musicbrainzId','coverPath'})
            if 'coverPath' in row:
                # A converter cannot invent a new request target.
                path=row['coverPath']
                if not e.cover_path(path) or path.encode('ascii') not in raw:
                    row.pop('coverPath')
        return e.validate_chart(dict(result,id=obj['id'],provider=obj['name']))
    finally:
        e._slots.release()
