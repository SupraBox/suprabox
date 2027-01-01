"""Offline instrumentation test with an ephemeral loopback Waitress server."""
import threading
import time
from unittest.mock import patch
from urllib.request import build_opener, ProxyHandler
from flask import Flask
from waitress import create_server
import performance as perf

app=Flask(__name__)
perf.install(app)

@app.get('/demo/<key>')
def demo(key):
    return 'ok'

http=create_server(app,host='127.0.0.1',port=0,threads=4)
thread=threading.Thread(target=http.run,daemon=True)
thread.start()
try:
    opener=build_opener(ProxyHandler({}))
    with opener.open('http://127.0.0.1:'+str(http.effective_port)+'/demo/private?secret=test',timeout=4) as response:
        assert response.read()==b'ok'
    baseline={}
    perf.sample(http,baseline)
    time.sleep(.1)
    perf.sample(http,baseline)
    report=perf.snapshot()
    print(report['points'][-1])
    assert report['points'][-1]['http']['workers']==4
    assert report['count']==1 and report['routes'][0]['route']=='GET /demo/<key>'
    assert 'private' not in str(report) and 'secret' not in str(report)
    with app.test_client() as client:
        for _ in range(2):
            assert client.get('/api/performance').json['count']==1
    assert perf.stats(range(1,101))['p95']==95
    now=time.monotonic()
    perf._requests.extend([(now-901,'old',2000,500),(now,'test',500,503)])
    result=perf.snapshot()
    assert result['errors']==result['slow']==1 and result['count']==2
    assert len(result['caches'])==3
    with patch.object(perf.resources_monitor,'_mounts',return_value=[]):
        perf.sample(None,{})
        assert perf.snapshot()['points'][-1]['memory'] is None
finally:
    http.close()
    thread.join(2)
print('Waitress, mesures, confidentialité et expiration OK')

test=Flask('perf')
perf.install(test)
@test.get('/collection/<kind>/<id>')
def resource(kind,id):
    with perf.measure('disk'),perf.measure('disk'):
        with perf.measure('sqlite'):
            perf.cache('Vignettes',kind=='cover')
    return 'ok'
with test.test_client() as client:
    for kind in ('cover','tags','secret'):
        assert client.get('/collection/'+kind+'/private').status_code==200
    report=perf.snapshot()
    assert 'private' not in str(report) and 'secret' not in str(report)
    routes={r['route']:r for r in report['routes']}
    for kind in ('cover','tags','<kind>'):
        row=routes['GET /collection/'+kind+'/<id>']
        assert row['parts']['disk']['count']==row['parts']['sqlite']['count']==1
    assert report['caches'][-1]==dict(label='Vignettes',hits=1,misses=2)
    assert perf.stats(range(1,101))['median']==50.5 and perf.stats(range(1,101))['p99']==99

with perf.measure('ollama'),perf.measure('ollama'):
    pass
assert perf.snapshot()['background']['ollama']['count']==1

# Check the real server's final header policy, including conditional requests.
import session_fixture, server, catalog, library_ui
with patch.object(library_ui,'data',{'files':{'fixture':{'id':'fixture'}}}), \
     patch.object(catalog,'cached_thumbnail',return_value=(b'jpeg','abc')):
    client=server.app.test_client()
    url='/collection/cover/fixture'
    auth=('admin','test')
    first=client.get(url,auth=auth)
    assert first.status_code==200 and first.cache_control.private and first.cache_control.no_cache
    headers={'If-None-Match':first.headers['ETag']}
    again=client.get(url,auth=auth,headers=headers)
    assert again.status_code==304 and again.cache_control.private and 'Cookie' in again.vary
    denied=client.get(url,headers=headers)
    assert denied.status_code==401 and denied.cache_control.no_store
