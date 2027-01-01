"""HTTP chart providers. No executable plugins. Only the worker fetches scheduled data."""
from concurrent.futures import Future
from datetime import date
import http.client
from functools import lru_cache
from PIL import Image
import ipaddress
import json
import os
import re
import socket
import stat
import ssl
import threading
import time
from urllib.parse import urlsplit
from uuid import UUID

from flask import Blueprint, jsonify, request
import pipeline as m
import secret_store
import module_policy

bp = Blueprint('extensions', __name__)
ORIGIN = 'third-party'
ACK_ACTIONS = frozenset(('install','add','package','rollback','accept','rotate','saveGithub'))
LIMIT = 256 * 1024
TIMEOUT = 8
INTERVALS = (1, 6, 12, 24, 168)
_lock = threading.RLock()
_slots = threading.BoundedSemaphore(4)
_busy = set()
_worker = None


def require(ok):
    if not ok:
        raise ValueError()


def text(value, size=120):
    require(isinstance(value, str) and 0 < len(value) <= size and value == value.strip()
            and value.isprintable() and not any(c in value for c in '<>'))
    return value


def identifier(value):
    require(re.fullmatch(r'[a-z0-9][a-z0-9._-]{0,63}', text(value, 64)))
    return value


def manifest(obj):
    require(isinstance(obj, dict) and type(obj.get('api')) is int and obj['api'] == 1
            and obj.get('capabilities') == ['charts'])
    version = text(obj['version'], 48)
    require(re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9._+-]*',version))
    return dict(id=identifier(obj['id']), name=text(obj['name'], 80), version=version, origin=ORIGIN)


def cover_path(path):
    return (isinstance(path,str) and len(path)<=300 and
            bool(re.fullmatch(r'/wp-content/uploads/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+[.](?:jpeg|jpg|png|webp)',path))
            and not {'.','..'}.intersection(path.split('/')))


def validate_chart(obj):
    require(isinstance(obj,dict))
    country, week = text(obj['country'],2), text(obj['week'],8)
    require(re.fullmatch('[A-Z]{2}',country) and re.fullmatch(r'[0-9]{4}-W[0-9]{2}',week))
    date.fromisocalendar(int(week[:4]), int(week[6:]), 1)
    albums = obj['albums']
    require(isinstance(albums,list) and 1 <= len(albums) <= 200)
    rows, seen = [], set()
    for row in albums:
        require(isinstance(row,dict))
        rank = row['rank']
        require(type(rank) is int and 1 <= rank <= 1000 and rank not in seen)
        seen.add(rank)
        item = dict(rank=rank, artist=text(row['artist'],200), title=text(row['title'],240))
        previous = row.get('previousRank')
        if previous is not None:
            require(type(previous) is int and 1 <= previous <= 1000)
            item['previousRank'] = previous
        mbid = row.get('musicbrainzId')
        if mbid is not None:
            require(isinstance(mbid,str) and str(UUID(mbid)) == mbid.lower() and UUID(mbid).int)
            item['musicbrainzId'] = mbid.lower()
        if cover_path(row.get('coverPath')):
            item['coverPath'] = row['coverPath']
        rows.append(item)
    return dict(id=identifier(obj['id']),provider=text(obj['provider']),country=country,
                week=week,albums=sorted(rows,key=lambda a:a['rank']))


_PRIVATE = tuple(map(ipaddress.ip_network, ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')))


def _origin(url):
    parts = urlsplit(text(url, 300))
    if parts.scheme=='http':
        # Only an explicitly provisioned, single-label Docker service and port.
        host = parts.hostname
        require(host and re.fullmatch(r'[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?',host)
                and host not in ('localhost','metadata','gateway','host','local','docker')
                and parts.port and url in (f'http://{host}:{parts.port}',f'http://{host}:{parts.port}/'))
        origin = f'http://{host}:{parts.port}'
        require(origin in {v.strip() for v in os.getenv('SUPRABOX_PLUGIN_ORIGINS','').split(',')})
        return origin
    require(parts.scheme=='https' and parts.hostname and parts.port in (None,443)
            and parts.netloc.lower() in (parts.hostname,parts.hostname+':443')
            and parts.path in ('','/') and '?' not in url and '#' not in url)
    host = parts.hostname
    require(len(host)<=253 and '.' in host and all(
        re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?',label) for label in host.split('.')))
    return 'https://'+host


def _resolve(host, port=443, private=False):
    addresses = socket.getaddrinfo(host,port,type=socket.SOCK_STREAM)
    require(addresses)
    for family, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if private:
            require(family==socket.AF_INET and any(ip in net for net in _PRIVATE))
            continue
        require(str(ip) != '168.63.129.16')
        require(family in (socket.AF_INET,socket.AF_INET6) and ip.is_global and not
                (ip.is_multicast or ip.is_reserved or ip.is_loopback or ip.is_link_local
                 or ip.is_unspecified or ip.is_private))
        if ip.version == 6:
            require(not (ip.ipv4_mapped or ip.sixtofour or ip.teredo or ip.is_site_local)
                    and ip in ipaddress.ip_network('2000::/3'))
    return addresses[0]


def _fetch(origin, endpoint, token, deadline, *, github=False):
    parts = urlsplit(_origin(origin))
    private = parts.scheme=='http'
    host, port = parts.hostname, parts.port or 443
    family, kind, proto, _, addr = _resolve(host,port,private)

    def remaining():
        left = deadline-time.monotonic()
        if left <= 0:
            raise TimeoutError()
        return left

    def connect(*args, **kwargs):
        sock = socket.socket(family,kind,proto)
        try:
            sock.settimeout(remaining())
            sock.connect(addr)
            return sock
        except BaseException:
            sock.close()
            raise

    # Pin the checked numeric address, preserve the original TLS hostname.
    if private:
        conn = http.client.HTTPConnection(host,port,timeout=remaining())
    else:
        conn = http.client.HTTPSConnection(host, timeout=remaining(), context=ssl.create_default_context())
    conn._create_connection = connect
    try:
        limit=LIMIT if token is not None else 2*1024**2
        headers={'Accept':'*/*','User-Agent':'SupraBox/1.0 (self-hosted music library)'}
        if token is not None:
            headers.update({'Accept':'application/json','Authorization':'Bearer '+token})
        if github:
            headers['Accept']='application/vnd.github.raw+json'
        conn.request('GET',endpoint,headers=headers)
        with conn.getresponse() as response:
            require(response.status==200 and (response.length is None or response.length<=limit))
            raw = bytearray()
            while len(raw)<=limit:
                remaining()
                chunk = response.read1(min(16384,limit+1-len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            require(len(raw)<=limit and response.length in (None,0))
            return bytes(raw) if github or token is None else json.loads(raw.decode('utf-8'))
    finally:
        conn.close()


def _probe(url, token, *, identify=False):
    origin = _origin(url)
    if os.getenv('SUPRABOX_SANDBOX')=='1':
        require(origin.startswith('http://'))  # _origin enforces the Docker allowlist
    require(re.fullmatch(r'[A-Za-z0-9._~+/-]+=*',text(token,2048)))
    deadline = time.monotonic()+TIMEOUT
    future = Future()

    def run():
        try:
            info = manifest(_fetch(origin,'/v1/manifest',token,deadline))
            chart = None if identify else validate_chart(_fetch(origin,'/v1/chart',token,deadline))
            # Never persist or display echoed credentials as provider metadata.
            require(token not in json.dumps([info,chart],ensure_ascii=False))
            future.set_result((info,chart))
        except Exception:
            future.set_exception(ValueError())
        finally:
            _slots.release()

    require(_slots.acquire(blocking=False))
    try:
        threading.Thread(target=run, daemon=True).start()
    except RuntimeError:
        _slots.release()
        raise
    return future.result(timeout=TIMEOUT)


KEY_DIR = '/run/suprabox-plugins'
_detection = threading.Lock()


def _managed_token(url):
    parts = urlsplit(_origin(url))
    require(parts.scheme=='http')
    directory = os.open(KEY_DIR, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(f'{parts.hostname}-{parts.port}.key',
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    finally:
        os.close(directory)
    with os.fdopen(fd, 'r', encoding='ascii') as handle:
        meta = os.fstat(fd)
        require(stat.S_ISREG(meta.st_mode) and meta.st_size <= 2050)
        return text(handle.read(2051).strip(),2048)


def _detect():
    # Bound total wait even when several configured providers are down.
    if not _detection.acquire(blocking=False):
        return jsonify(error='Détection en cours.'),409
    try:
        from concurrent.futures import ThreadPoolExecutor
        origins = list(dict.fromkeys(v.strip() for v in
                       os.getenv('SUPRABOX_PLUGIN_ORIGINS','').split(',') if v.strip()))[:12]
        def inspect(url):
            try:
                url = _origin(url)
                require(url.startswith('http://'))
            except ValueError:
                return None  # Never echo an invalid environment entry.
            try:
                info,_ = _probe(url,_managed_token(url),identify=True)
                return dict(origin=ORIGIN,url=url,manifest=info)
            except (OSError,ValueError,RuntimeError,KeyError,TypeError):
                return dict(origin=ORIGIN,url=url,manifest=None)
        with ThreadPoolExecutor(max_workers=3) as pool:
            found=[item for item in pool.map(inspect,origins) if item]
        with _lock:
            return _public(_load(),detected=found)
    finally:
        _detection.release()


def _load():
    path = m.STATE/'extensions.json'
    if not path.exists():
        return {}
    return secret_store.read(path)['providers']


def _save(items):
    secret_store.write(m.STATE/'extensions.json',dict(providers=items))


def _notify(item, enabled):
    # All requests and scheduled updates converge here, including offline removal.
    if item.get('kind')=='search-link':
        return
    import discovery
    import sqlite3
    if not (m.STATE/'community.sqlite').is_file():
        return
    try:
        if enabled:
            discovery.charts.save(item['chart'])
        discovery.c.store('chart-hidden:plugin.' + item['chart']['id'], not enabled)
        discovery.state['version'] += 1
    except (ValueError, KeyError, TypeError, sqlite3.Error):
        _event(item,'error')


def _event(item, status):
    item['status'] = status
    item['log'] = [dict(time=int(time.time()),status=status),*item['log']][:10]


# Only serve thumbnails from an active installed package. The browser never
# supplies the path or host. The HTTPS fetch pins public DNS and refuses redirects.
_image_slots=threading.BoundedSemaphore(2)


@lru_cache(maxsize=384)
def _thumbnail(origin,path):
    from PIL import ImageOps
    from io import BytesIO
    raw=_fetch(origin,path,None,time.monotonic()+7)
    with Image.open(BytesIO(raw),formats=('JPEG','PNG','WEBP')) as im:
        require(im.width*im.height<=12_000_000 and not getattr(im,'is_animated',False))
        im.thumbnail((300,300))
        out=BytesIO()
        ImageOps.exif_transpose(im).convert('RGB').save(out,'JPEG',quality=85)
        return out.getvalue()


@bp.get('/discover/art/<source>/<digest>')
def chart_art(source,digest):
    import plugin_packages as packages
    import weekly_charts
    from flask import abort,Response
    if not source.startswith('plugin.') or not re.fullmatch('[a-f0-9]{64}',digest):
        abort(404)
    try:
        with _lock:
            item=_load().get(source[7:])
        if not item or not item['enabled'] or not item.get('chart') or not item.get('document'):
            abort(404)
        doc=item['document']
        require(doc['type'] in ('wasm-chart','json-chart') and doc['id']==source[7:])
        origin='https://'+urlsplit(packages._url(doc)).netloc
        path=next((p for row in item['chart']['albums'] if cover_path(p:=row.get('coverPath'))
                   and weekly_charts.cover_url(source,p)==request.path),None)
        if not path:
            abort(404)
        if not _image_slots.acquire(blocking=False):
            return '',503
        try:
            data=_thumbnail(origin,path)
        finally:
            _image_slots.release()
        response=Response(data,mimetype='image/jpeg')
        response.cache_control.private=True
        response.cache_control.no_cache=True
        response.add_etag()
        return response.make_conditional(request)
    except (ValueError,TypeError,KeyError,OSError,RuntimeError,Image.DecompressionBombError,http.client.HTTPException):
        abort(404)


def charts():
    """Local only. One invalid provider cannot suppress other rankings."""
    result = []
    with _lock:
        try:
            items = _load()
        except (OSError,ValueError,RuntimeError,KeyError):
            return []
    for item in items.values():
        try:
            if item.get('chart') and item['enabled'] is True and 0 <= time.time()-item['updated'] <= 7*86400:
                result.append(validate_chart(item['chart']))
        except (TypeError,KeyError,ValueError):
            continue
    return result


def _history_entry(entry):
    # The administrator needs the prior destination, never the manifest or its query.
    summary = dict(version=entry['version'], digest=entry['digest'],kind=entry['document'].get('type'))
    try:
        parts = urlsplit(entry['document']['url'])
        if parts.scheme == 'https' and parts.hostname:
            summary['url'] = _origin('https://'+parts.hostname)
    except (ValueError, KeyError, TypeError):
        pass
    return summary


def _public(items, **extra):
    fields = ('id','name','version','url','enabled','hours','status','updated','next','log','pending')
    return jsonify(origin=ORIGIN,extensions=[dict({k:item[k] for k in fields},origin=ORIGIN,busy=item['id'] in _busy,
                    kind=item.get('kind'),digest=item.get('digest'),repo=item.get('repo'),hasGithubToken=bool(item.get('githubToken')),
                    history=[_history_entry(h) for h in item.get('history',[])])
                               for item in items.values()],**extra)


def _refresh(key, accept=None, replacement=None, *, scheduled=False):
    with _lock:
        item = _load()[key]
        require(key not in _busy)
        if scheduled and (item['enabled'] is not True or item['next']>time.time()):
            return
        if accept is not None:
            require(accept and accept == item['pending'])
        _busy.add(key)
    try:
        try:
            if item.get('kind'):
                import plugin_packages
                require(not replacement and not accept)
                info={f:item[f] for f in ('id','name','version')}
                try:
                    # Revalidate the exact approved document before any network
                    # or conversion work. Never follow a newer remote manifest.
                    checked,document = plugin_packages.read(dict(
                        document=json.dumps(item['document'],ensure_ascii=False), repo=item['repo']))
                    require(checked['id']==key and all(checked[f]==item[f] for f in
                            ('id','kind','url','version','digest')))
                    chart=plugin_packages.fetch(document)
                except Exception:
                    raise ValueError() from None
            else:
                info, chart = _probe(item['url'], replacement or item['token'])
                require(info['id']==key and chart['id']==item['chart']['id'])
            if accept is not None:
                require(info['version']==accept)
        except (ValueError,TimeoutError,KeyError,RuntimeError):
            status = 'error'
        else:
            if info['version']!=item['version'] and not accept:
                item['pending'] = info['version']
                status = 'update'
            else:
                item.update(info,chart=chart,updated=int(time.time()),pending=None)
                if replacement:
                    item['token'] = replacement
                status = 'ok'
        with _lock:
            items = _load()
            item['next'] = int(time.time())+item['hours']*3600
            _event(item,status)
            items[key] = item
            if status=='ok' and item['enabled']:
                _notify(item,True)
            _save(items)
            return status
    finally:
        with _lock:
            _busy.discard(key)


def _tick():
    if not module_policy.enabled('discovery'):
        return
    with _lock:
        due = [k for k,v in _load().items() if v['enabled'] is True and v['next']<=time.time()]
    for key in due:
        if not module_policy.enabled('discovery'):
            return
        try:
            _refresh(key,scheduled=True)
        except (KeyError,ValueError,OSError,RuntimeError):
            continue


def _poll():
    while True:
        try:
            _tick()
        except (KeyError,ValueError,OSError,RuntimeError):
            pass
        time.sleep(60)


def start():
    global _worker
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_poll,daemon=True,name='charts')
            _worker.start()


def _transition(current,info,rollback=False):
    """Only chart converters may change runtime. No new destination or rights."""
    require(current['id']==info['id'] and current['repo']==info['repo'])
    old,new=current['kind'],info['kind']
    if old==new:
        return None
    plain=('html-chart','json-chart')
    require((old in plain and new=='wasm-chart') or
            (rollback and old=='wasm-chart' and new in plain))
    require(current['url']==info['url'] and current['version']!=info['version'])
    return {'from':old,'to':new}


def _github(body,action):
    """Only use a saved credential for the installed repository's fixed manifest."""
    if not request.is_secure:
        return jsonify(error='HTTPS requis pour les jetons enregistrés.'),403
    key=identifier(body['id'])
    with _lock:
        items=_load()
        current=items[key]
        repo=current['repo']
        require(key not in _busy and re.fullmatch(r'[a-zA-Z0-9_-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*',repo))
        if action=='forgetGithub':
            current.pop('githubToken',None)
            _save(items)
            return _public(items)
        token=body['credential'] if action=='saveGithub' else current['githubToken']
        require(re.fullmatch('[a-zA-Z0-9_-]{16,255}',text(token,255)))
        _busy.add(key)
    try:
        try:
            import plugin_packages
            raw=_fetch('https://api.github.com','/repos/'+repo+'/contents/suprabox.json',
                       token,time.monotonic()+TIMEOUT,github=True)
            require(token.encode() not in raw)
            document=raw.decode('utf-8')
            info,obj=plugin_packages.read(dict(document=document,repo=repo))
            require(info['id']==key)
            _transition(current,info)
        except Exception:
            return jsonify(error='GitHub indisponible, accès refusé ou manifeste incompatible.'),502
        if action=='checkGithub':
            return jsonify(origin=ORIGIN,document=document,repo=repo)
        with _lock:
            items=_load()
            items[key]['githubToken']=token
            _save(items)
            return _public(items)
    finally:
        with _lock:
            _busy.discard(key)


def _package(body,action):
    import plugin_packages
    approval=body
    if action=='rollback':
        key=identifier(body['id'])
        with _lock:
            previous=_load()[key]['history'][0]
            require(previous['digest']==body['digest'])
            body=dict(document=json.dumps(previous['document'],ensure_ascii=False),repo=previous['repo'])
    info,document=plugin_packages.read(body)
    key=info['id']
    with _lock:
        items=_load()
        current=items.get(key)
        change=_transition(current,info,action=='rollback') if current else None
        if action=='preview':
            return jsonify(origin=ORIGIN,transition=change,package=dict(info,origin=ORIGIN),current=current['version'] if current else None,
                           same=bool(current and current['digest']==info['digest']),
                           before=current['digest'] if current else None)
        require(key not in _busy)
        if change:
            require(approval.get('before')==current['digest'] and
                    approval.get('formatChange')==change)
        if action=='rollback':
            require(key==approval['id'] and current and current['history'] and
                    current['history'][0]['digest']==info['digest']==approval['digest'])
        else:
            require(body['digest']==info['digest'] and
                    body['before']==(current['digest'] if current else None))
            if current:
                require(info['version']!=current['version'])
        require(current or len(items)<12)
        require(all(k==key or (i['url']!=info['url'] and (i.get('chart') or {}).get('id')!=key)
                    for k,i in items.items()))
        _busy.add(key)
    try:
        try:
            chart=plugin_packages.fetch(document)
            if change and current.get('chart'):
                require(chart['country']==current['chart']['country'])
                if current['kind']=='html-chart':
                    require(len(chart['albums'])==current['document']['count'])
        except Exception:
            if current:
                with _lock:
                    items=_load()
                    _event(items[key],'error')
                    _save(items)
            return jsonify(error='Source ou format invalide. Vérifie le fournisseur et le manifeste.'),502
        with _lock:
            items=_load()
            require(all(k==key or (i['url']!=info['url'] and (i.get('chart') or {}).get('id')!=key)
                        for k,i in items.items()))
            require(items.get(key)==current and (current or len(items)<12))
            history=[]
            if current:
                previous={f:current[f] for f in ('version','document','digest','repo')}
                history=[previous]+[h for h in current['history'] if h['digest']!=info['digest']][:2]
            now=int(time.time())
            item=dict(info,document=document,chart=chart,history=history,pending=None,
                      enabled=bool(current and current['enabled']),hours=current['hours'] if current else 168,
                      updated=now,log=current['log'] if current else [])
            if current and current.get('githubToken'):
                item['githubToken']=current['githubToken']
            item['next']=now+item['hours']*3600
            _event(item,'rollback' if action=='rollback' else 'migrated' if change else 'updated' if current else 'installed')
            items[key]=item
            _save(items)
            _notify(item,item['enabled'])
            return _public(items)
    finally:
        with _lock:
            _busy.discard(key)


def search_services():
    try:
        with _lock:
            return {'plugin.'+v['id']:(v['name'],v['url']) for v in _load().values()
                    if v.get('kind')=='search-link' and v['enabled']}
    except (OSError,ValueError,RuntimeError,KeyError):
        return {}


@bp.route('/admin/extensions',methods=['GET','POST'])
def admin():
    try:
        if request.method=='GET':
            with _lock:
                return _public(_load())
        body = request.get_json(silent=True)
        require(isinstance(body,dict))
        action = body['action']
        require(isinstance(action,str))
        if action=='configure':
            require(type(body.get('enabled')) is bool)
        if (action in ACK_ACTIONS or (action=='configure' and body['enabled'])) and (
                body.get('thirdPartyAcknowledged') is not True):
            return jsonify(origin=ORIGIN,error='Confirme explicitement les risques liés à cette extension tierce.'),403
        if action in ('saveGithub','forgetGithub','checkGithub'):
            return _github(body,action)
        if action in ('preview','package','rollback'):
            return _package(body,action)
        if action=='detect':
            return _detect()
        if action in ('test','install','add'):
            url = _origin(body['url'])
            token = _managed_token(url) if action=='add' else body['token']
            info,chart = _probe(url,token)
            if action=='test':
                return jsonify(origin=ORIGIN,manifest=info,count=len(chart['albums']))
            # Existing clients may submit a preview without the display label.
            require(isinstance(body['manifest'],dict) and dict(body['manifest'],origin=ORIGIN)==info)
            key = info['id']
            with _lock:
                items = _load()
                require(len(items)<12 and key not in items and key not in _busy and all(
                    v['url']!=url and (v.get('chart') or {}).get('id')!=chart['id'] for v in items.values()))
                item = dict(info,url=url,token=token,enabled=False,hours=168 if action=='add' else 24,log=[],
                            updated=int(time.time()),next=0,pending=None,chart=chart)
                _event(item,'installed')
                items[key] = item
                _save(items)
                return _public(items)
        key = identifier(body['id'])
        if action in ('refresh','accept','rotate'):
            token = text(body['token'],2048) if action=='rotate' else None
            version = text(body['version'],48) if action=='accept' else None
            status = _refresh(key,version,token)
            if status=='error' or (token and status!='ok'):
                return jsonify(error='Test impossible. La clé et le dernier classement sont conservés.'),502
            with _lock:
                return _public(_load())
        with _lock:
            items = _load()
            item = items[key]
            require(key not in _busy)
            if action=='configure':
                if 'expected' in body:
                    require(body['expected']=={k:item[k] for k in ('url','version','enabled','hours')})
                require(type(body['enabled']) is bool and type(body['hours']) is int
                        and body['hours'] in INTERVALS)
                item.update(enabled=body['enabled'],hours=body['hours'],next=int(time.time()))
                _event(item,'enabled' if item['enabled'] else 'disabled')
            elif action=='remove':
                del items[key]
            else:
                raise ValueError()
            _save(items)
            _notify(item, action!='remove' and item['enabled'])
            return _public(items)
    except (ValueError,KeyError,TypeError,TimeoutError,IndexError):
        return jsonify(error='Vérifie l’adresse autorisée, la clé, la réponse et la disponibilité de l’extension.'),400
    except (RuntimeError,OSError):
        return jsonify(error='Stockage ou service indisponible.'),503
