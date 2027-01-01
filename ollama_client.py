"""Local-only Ollama adapter. Register bp behind SupraBox admin and CSRF guards."""
from concurrent.futures import Future
import http.client
from ipaddress import ip_address, ip_network
import json
import math
import os
import re
import socket
import tempfile
import threading
import time
from urllib.parse import urlsplit

from flask import Blueprint, jsonify, request
import pipeline as m
import performance
import module_policy

bp = Blueprint('ollama_client', __name__)
DEFAULT = dict(enabled=False, url='http://ollama:11434', model='')
NETWORKS = tuple(map(ip_network, ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16',
                                  '127.0.0.0/8','::1/128','fc00::/7')))
LIMIT = 512*1024
SLOTS = threading.BoundedSemaphore(2)
INVALID = 'Réponse Ollama invalide ou non conforme au schéma.'


def require(condition, reason=INVALID):
    if not condition:
        raise ValueError(reason)


_guard = threading.Lock()
_sockets = set()
_epoch = 0


def module_disabled():
    global _epoch
    with _guard:
        _epoch += 1
        for sock in _sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _enabled(epoch=None):
    require(module_policy.enabled('ollama') and (epoch is None or epoch == _epoch),
            'Ollama est désactivé.')


def _url(value):
    error = 'Indique une adresse HTTP ou HTTPS privée, sans identifiants ni chemin.'
    require(isinstance(value,str) and 0<len(value)<=300 and value.isascii()
            and not re.search(r'[\s\\?#@%]',value) and value.isprintable(),error)
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise ValueError(error) from None
    require(parts.scheme in ('http','https') and parts.hostname and parts.path in ('','/')
            and not parts.netloc.endswith(':') and port!=0,error)
    try:
        address = ip_address(parts.hostname)
    except ValueError:
        require(re.fullmatch(r'[a-zA-Z0-9_][a-zA-Z0-9_.-]*',parts.hostname),error)
    else:
        require(any(address in net for net in NETWORKS),error)
    return value.rstrip('/')


def _model(value):
    return (isinstance(value,str) and re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9._/-]*(?::[A-Za-z0-9._-]+)?',value)
            and len(value)<=256 and '..' not in value and 'cloud' not in value.lower())


def _settings(data):
    require(isinstance(data,dict) and type(data.get('enabled')) is bool,
            'Activation Ollama incorrecte.')
    model = data.get('model','')
    require((model=='' and not data['enabled']) or _model(model),'Choisis un modèle local.')
    return dict(enabled=data['enabled'],url=_url(data.get('url')),model=model)


def config():
    if not module_policy.enabled('ollama'):
        return DEFAULT.copy()
    try:
        return _settings(json.loads((m.STATE/'ollama.json').read_text()))
    except FileNotFoundError:
        return DEFAULT.copy()
    except (OSError,ValueError,RecursionError):
        raise ValueError('Réglages Ollama illisibles.') from None


def _save(cfg):
    with tempfile.NamedTemporaryFile('w',dir=m.STATE,delete=False) as handle:
        try:
            json.dump(cfg,handle)
            handle.flush()
            os.fsync(handle.fileno())
            os.replace(handle.name,m.STATE/'ollama.json')
        finally:
            m.Path(handle.name).unlink(missing_ok=True)


def _resolve(parts):
    port = parts.port or (443 if parts.scheme=='https' else 80)
    addresses = socket.getaddrinfo(parts.hostname,port,type=socket.SOCK_STREAM)
    require(addresses and all(any(ip_address(row[4][0]) in net for net in NETWORKS)
                              for row in addresses),'L’adresse Ollama doit rester sur le réseau privé.')
    return addresses[0]


def _json(raw):
    def fields(pairs):
        result = dict(pairs)
        require(len(result)==len(pairs))
        return result
    def number(token):
        value = float(token)
        require(math.isfinite(value))
        return value
    return json.loads(raw,object_pairs_hook=fields,parse_constant=number,parse_float=number)


def _exchange(url,path,payload,deadline,epoch):
    _enabled(epoch)
    parts = urlsplit(_url(url))
    family,kind,proto,_,address = _resolve(parts)
    def remaining():
        left = deadline-time.monotonic()
        if left<=0:
            raise TimeoutError()
        return left

    # Connect to the checked numeric address, keeping the hostname for Host and TLS.
    def connect(*args,**kwargs):
        sock = socket.socket(family,kind,proto)
        try:
            sock.settimeout(min(5,remaining()))
            _enabled(epoch)
            sock.connect(address)
            sock.settimeout(remaining())
            return sock
        except BaseException:
            sock.close()
            raise

    cls = http.client.HTTPSConnection if parts.scheme=='https' else http.client.HTTPConnection
    conn = cls(parts.hostname,parts.port,timeout=remaining())
    conn._create_connection = connect
    response = active = None
    try:
        conn.connect()
        active = conn.sock
        with _guard:
            _sockets.add(active)
        _enabled(epoch)
        conn.request('POST' if payload else 'GET',path,body=payload,
                     headers={'Accept':'application/json','Content-Type':'application/json'})
        response = conn.getresponse()
        require(response.status==200,'Ollama a refusé la demande. Vérifie le modèle et le serveur.')
        require(response.length is None or response.length<=LIMIT,'Réponse Ollama trop volumineuse.')
        raw = bytearray()
        while len(raw)<=LIMIT:
            remaining()
            chunk = response.read1(min(16384,LIMIT+1-len(raw)))
            if not chunk:
                break
            raw.extend(chunk)
        require(len(raw)<=LIMIT,'Réponse Ollama trop volumineuse.')
        _enabled(epoch)
        result = _json(raw)
        require(isinstance(result,dict))
        return result
    finally:
        with _guard:
            _sockets.discard(active)
        if response is not None:
            response.close()
        conn.close()


def _request(url,path,payload=None,*,chat_timeout=60):
    epoch = _epoch
    _enabled(epoch)
    timeout = chat_timeout if payload else 8
    deadline = time.monotonic()+timeout
    require(SLOTS.acquire(blocking=False),'Ollama est occupé. Réessaie plus tard.')
    future = Future()
    def worker():
        try:
            future.set_result(_exchange(url,path,payload,deadline,epoch))
        except Exception as exc:
            future.set_exception(exc)
        finally:
            SLOTS.release()
    # The HTTP worker does not carry the Flask request context.
    with performance.measure('ollama'):
        try:
            threading.Thread(target=worker,daemon=True).start()
        except RuntimeError:
            SLOTS.release()
            raise ValueError('Ollama indisponible.') from None
        try:
            return future.result(timeout)
        except TimeoutError:
            raise ValueError('Délai de réponse Ollama dépassé.') from None
        except (json.JSONDecodeError,UnicodeError,RecursionError):
            raise ValueError(INVALID) from None
        except (OSError,http.client.HTTPException):
            raise ValueError('Ollama inaccessible. Vérifie son adresse et sa disponibilité.') from None


def _installed(url):
    rows = _request(url,'/api/tags').get('models')
    require(isinstance(rows,list))
    return {row['name']:row.get('digest') for row in rows if isinstance(row,dict) and _model(row.get('name'))
            and not row.get('remote_host') and not row.get('remote_model')}


def discover(url):
    return sorted(_installed(url))


def _validate(value,schema):
    """Supported structured-output vocabulary. Reject unhandled constraints."""
    require(isinstance(schema,dict) and not schema.keys()-{
        'type','properties','required','additionalProperties','items','minItems','maxItems',
        'minLength','maxLength','enum','minimum','maximum','description','title','uniqueItems','const'})
    kind = {dict:'object',list:'array',str:'string',bool:'boolean',int:'integer',
            float:'number',type(None):'null'}[type(value)]
    types = schema.get('type',[])
    types = types if isinstance(types,list) else [types]
    require(not types or kind in types or (kind=='integer' and 'number' in types))
    for options in ([schema['const']] if 'const' in schema else None,schema.get('enum')):
        if options is not None:
            require(any(type(value)==type(x) and value==x for x in options))
    if kind=='object':
        props = schema.get('properties',{})
        require(set(schema.get('required',[]))<=value.keys())
        for key,item in value.items():
            rule = props.get(key,schema.get('additionalProperties',True))
            if rule is not True:
                _validate(item,rule)
    elif kind=='array':
        require(schema.get('minItems',0)<=len(value)<=schema.get('maxItems',LIMIT))
        if schema.get('uniqueItems'):
            require(len({json.dumps(x,sort_keys=True) for x in value})==len(value))
        for item in value:
            _validate(item,schema.get('items',{}))
    elif kind=='string':
        require(schema.get('minLength',0)<=len(value)<=schema.get('maxLength',LIMIT))
    elif kind in ('integer','number'):
        require(math.isfinite(value) and schema.get('minimum',-math.inf)<=value<=schema.get('maximum',math.inf))


def _chat(prompt,schema,cfg,*,timeout=60):
    require(cfg['enabled'],'Ollama est désactivé.')
    require(isinstance(prompt,str) and prompt.strip() and len(prompt)<=16000
            and isinstance(schema,dict),'Demande Ollama incorrecte ou trop longue.')
    body = dict(model=cfg['model'],messages=[dict(role='user',content=prompt)],
                format=schema,think=False,stream=False,options=dict(num_ctx=4096,num_predict=1024,temperature=0))
    payload = json.dumps(body,ensure_ascii=False,allow_nan=False).encode()
    require(len(payload)<=65536,'Demande Ollama trop longue.')
    installed = _installed(cfg['url'])
    require(cfg['model'] in installed,'Modèle local absent. Actualise la liste.')
    result = _request(cfg['url'],'/api/chat',payload,chat_timeout=timeout)
    require(result.get('done') is True and result.get('done_reason')!='length'
            and not result.get('error') and result.get('model',cfg['model'])==cfg['model'])
    content = result['message']['content']
    require(isinstance(content,str) and len(content)<=65536)
    value = _json(content)
    require(isinstance(value,dict))
    _validate(value,schema)
    return value,dict(result,installedDigest=installed[cfg['model']])


def generate(prompt,schema,cfg):
    try:
        return _chat(prompt,schema,_settings(cfg))[0]
    except (KeyError,TypeError,OverflowError,RecursionError,json.JSONDecodeError,UnicodeError):
        raise ValueError(INVALID) from None


def _resident(cfg):
    """None means unavailable, {} means a successful read without this model."""
    try:
        rows = _request(cfg['url'],'/api/ps').get('models')
        if not isinstance(rows,list):
            return None
        for row in rows:
            if not isinstance(row,dict) or not isinstance(row.get('name') or row.get('model'),str):
                return None
            if cfg['model'] in (row.get('name'),row.get('model')):
                return row
        return {}
    except (ValueError,OSError,http.client.HTTPException):
        return None


def _counter(value):
    return value if type(value) is int and 0<=value<2**63 else None


def _rate(result):
    count = _counter(result.get('eval_count'))
    duration = _counter(result.get('eval_duration'))
    return round(count*1e9/duration,1) if count and duration else None


def measure(cfg,prompt,schema):
    """Time one explicit comparison, without modifying settings or unloading models."""
    try:
        selected = _settings(dict(cfg,enabled=True))
        before = _resident(selected)
        start = time.monotonic()
        try:
            value,result = _chat(prompt,schema,selected,timeout=150)
        finally:
            elapsed = round((time.monotonic()-start)*1000)
            after = _resident(selected) or {}
    except (KeyError,TypeError,OverflowError,RecursionError,json.JSONDecodeError,UnicodeError):
        raise ValueError(INVALID) from None

    def milliseconds(field):
        ns = _counter(result.get(field))
        return round(ns/1e6,3) if ns is not None else None

    digest = next((d for d in (after.get('digest'),result.get('installedDigest'),
                               result.get('digest'),(before or {}).get('digest'))
                   if isinstance(d,str) and re.fullmatch('[A-Za-z0-9._:-]{1,128}',d)),None)
    return value,dict(elapsedMs=elapsed,loadMs=milliseconds('load_duration'),
                      promptMs=milliseconds('prompt_eval_duration'),evalMs=milliseconds('eval_duration'),
                      tokensPerSecond=_rate(result),loadedBefore=None if before is None else bool(before),
                      vramBytes=_counter(after.get('size_vram')),sizeBytes=_counter(after.get('size')),
                      digest=digest)


def benchmark(cfg):
    schema = dict(type='object',properties={'ok':dict(type='boolean')},
                  required=['ok'],additionalProperties=False)
    start = time.monotonic()
    value,result = _chat('Réponds uniquement avec cet objet JSON : {"ok":true}',schema,dict(cfg,enabled=True))
    require(value['ok'] is True)
    return dict(model=cfg['model'],elapsedMs=round((time.monotonic()-start)*1000),tokensPerSecond=_rate(result))


@bp.route('/admin/ollama',methods=['GET','POST'])
def admin():
    if not module_policy.enabled('ollama'):
        return jsonify(error='Ollama est désactivé.'),403
    try:
        if request.method=='GET':
            return jsonify(config())
        data = request.get_json(silent=True)
        require(isinstance(data,dict),'Requête incorrecte.')
        action = data.get('action')
        if action=='discover':
            return jsonify(models=discover(_url(data.get('url'))))
        require(action in ('save','test'),'Action inconnue.')
        cfg = _settings(dict(data,enabled=True) if action=='test' else data)
        if action=='test':
            return jsonify(benchmark(cfg))
        if cfg['enabled']:
            require(cfg['model'] in discover(cfg['url']),'Modèle local absent. Actualise la liste.')
        _save(cfg)
        return jsonify(cfg)
    except (KeyError,TypeError,OverflowError,RecursionError,json.JSONDecodeError,UnicodeError):
        return jsonify(error=INVALID),400
    except ValueError as exc:
        return jsonify(error=str(exc)),400
    except OSError:
        return jsonify(error='Impossible d’enregistrer les réglages Ollama.'),500
