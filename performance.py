"""Bounded in-process diagnostics. Only Flask route templates enter the log."""
from collections import defaultdict, deque
import json
import os
import tempfile
import logging
import threading
import time
from flask import g, jsonify, request
from contextlib import contextmanager
from flask import has_request_context
import resources_monitor

APP_VERSION = '1.4.4-beta.2'
WINDOW = 900
SLOW = 500
_guard = threading.Lock()
_requests = deque(maxlen=4096)
_background = defaultdict(lambda:deque(maxlen=4096))
_local = threading.local()
_samples = deque(maxlen=180)
_started = time.monotonic()


_hits = defaultdict(lambda: [0,0])
_PHASES = ('disk','sqlite','jellyfin','musicbrainz','ollama')

@contextmanager
def measure(kind):
    """Inclusive wall time per instrumented category, never count recursion twice."""
    request_parts = g.get('perf_parts') if has_request_context() else None
    if not hasattr(_local,'active'):
        _local.active=set()
    if kind not in _PHASES or kind in _local.active:
        yield
        return
    _local.active.add(kind)
    start=time.perf_counter()
    try:
        yield
    finally:
        _local.active.remove(kind)
        elapsed=(time.perf_counter()-start)*1000
        if request_parts is not None:
            request_parts[kind]+=elapsed
        elif not has_request_context():
            with _guard:
                _background[kind].append((time.monotonic(),elapsed))

def cache(label,hit):
    with _guard:
        if len(_hits)<48 or label in _hits:
            _hits[label][0 if hit else 1]+=1

def route_name():
    rule=request.url_rule.rule
    args=request.view_args or {}
    for key,allowed in [('kind',('cover','tags')),('operation',('stream','gain','waveform','signal','lyrics'))]:
        if args.get(key) in allowed and rule in ('/collection/<kind>/<id>','/listen/<operation>/<key>'):
            rule=rule.replace('<'+key+'>',args[key])
    return request.method+' '+rule

def install(app):
    @app.before_request
    def begin_timing():
        if request.endpoint not in ('static','performance_data','performance_page') and request.url_rule:
            g.perf_parts=defaultdict(float)
            g.perf_start = time.perf_counter()

    @app.after_request
    def finish_timing(response):
        start = g.pop('perf_start',None)
        if start is not None:
            duration = (time.perf_counter()-start)*1000
            name = route_name()
            with _guard:
                _requests.append((time.monotonic(),name,duration,response.status_code,dict(g.perf_parts)))
        return response

    @app.get('/performance')
    def performance_page():
        return app.send_static_file('performance.html')

    @app.get('/api/performance')
    def performance_data():
        return jsonify(snapshot())


def occupancy(http):
    dispatcher = getattr(http,'task_dispatcher',None)
    if dispatcher is None:
        return None
    with dispatcher.lock:
        return dict(active=dispatcher.active_count,workers=len(dispatcher.threads),queued=len(dispatcher.queue))


def sample(http,baseline):
    stamp = time.monotonic()
    resources = resources_monitor.sample(baseline)
    point = dict(**resources,http=occupancy(http),at=int(time.time()))
    with _guard:
        _samples.append((stamp,point))


def start(http):
    def collect():
        baseline = {}
        while True:
            try:
                sample(http,baseline)
            except Exception:
                logging.exception('Mesure des ressources indisponible')
            time.sleep(5)
    threading.Thread(target=collect,name='performance',daemon=True).start()


def stats(values):
    times = sorted(values)
    n = len(times)
    median=round((times[(n-1)//2]+times[n//2])/2,1) if n else None
    return dict(count=n,median=median,p99=round(times[(99*n-1)//100],1) if n else None,p95=round(times[(95*n-1)//100],1) if n else None,
                slow=sum(t>=SLOW for t in times),maximum=round(times[-1],1) if n else None)


_history_lock=threading.Lock()
_HISTORY_LIMIT=100


def retag_history():
    import pipeline
    path=pipeline.STATE/'edition-timings.json'
    try:
        if path.is_symlink() or path.stat().st_size>1024*1024:
            return []
        rows=json.loads(path.read_bytes())
        return rows[:_HISTORY_LIMIT] if isinstance(rows,list) else []
    except (ValueError,OSError):
        return []


def record_retag(action,album,plan,steps,elapsed,failed):
    """Admin diagnostics only. No paths, user IDs, raw exceptions or tokens."""
    import pipeline
    kind=plan.get('kind',action)
    if kind not in ('retag','retag-both','retag-opus'):
        return
    items=plan.get('items',[])
    row=dict(at=int(time.time()),operation=plan.get('id'),kind=kind,
             phase='apply' if action=='publish' else 'preview',failed=bool(failed),
             album=str(album.get('album') or plan.get('name') or '')[:160],
             artist=str(album.get('artist') or '')[:120],count=len(items) if items else None,
             changed=sum(not r.get('unchanged') for r in items) if items else None,
             total=round(elapsed,3),steps=[(label[:96],seconds) for label,seconds in steps[:48]])
    path=pipeline.STATE/'edition-timings.json'
    with _history_lock:
        rows=[row]+retag_history()[:_HISTORY_LIMIT-1]
        with tempfile.NamedTemporaryFile(dir=pipeline.STATE,delete=False) as out:
            try:
                out.write(json.dumps(rows,ensure_ascii=False).encode())
                out.close()
                os.replace(out.name,path)
            finally:
                if os.path.exists(out.name):
                    os.unlink(out.name)


def snapshot():
    import acoustic, catalog
    now = time.monotonic()
    with _guard:
        rows = [r for r in _requests if r[0]>=now-WINDOW]
        bg={k:[v for t,v in values if t>=now-WINDOW] for k,values in _background.items()}
        extra=[dict(label=k,hits=h,misses=m) for k,(h,m) in _hits.items()]
        points = [p for t,p in _samples if t>=now-WINDOW]
    routes = defaultdict(list)
    parts=defaultdict(lambda:defaultdict(list))
    for _,route,ms,code,*extra_parts in rows:
        for kind,value in (extra_parts[0] if extra_parts else {}).items():
            parts[route][kind].append(value)
        routes[route].append(ms)
    endpoints = [dict(route=k,parts={c:stats(t) for c,t in parts[k].items()},**stats(v)) for k,v in routes.items()]
    endpoints.sort(key=lambda r:r['maximum'],reverse=True)
    caches = []
    for label,fn in [('Pochettes intégrées',catalog._embedded_thumbnail),
                     ('Pochettes externes',catalog._external_thumbnail),
                     ('Empreintes audio',acoustic.load)]:
        cache=fn.cache_info()
        caches.append(dict(label=label,hits=cache.hits,misses=cache.misses,
                           used=cache.currsize,capacity=cache.maxsize))
    return dict(retags=retag_history(),background={k:stats(v) for k,v in bg.items() if v},version=APP_VERSION,uptime=int(now-_started),points=points,caches=caches+extra,
                window=WINDOW,limit=_requests.maxlen,threshold=SLOW,routes=endpoints,
                errors=sum(code>=500 for _,_,_,code,*_ in rows),**stats(ms for _,_,ms,*_ in rows))
