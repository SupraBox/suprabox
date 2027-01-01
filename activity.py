"""Small snapshots for the shared header, independent of media and queue scans."""
import module_policy
import threading
import batch
import discovery
import module_policy
import gain_audit
import health_ui
import library_ui as lib
import ollama_compare
import organize
import playlist_audio

_imports={}
_guard=threading.Lock()


def update(job):
    with _guard:
        if job['status'] in ('running','comparing','waiting','queued','queued_compare','queued_publish'):
            _imports[job['id']]={k:job.get(k) for k in ('status','phase','album','name','progress')}
        else:
            _imports.pop(job['id'],None)


def current_phase():
    with _guard:
        return next((j.get('phase') for j in _imports.values() if j['status'] in ('running','comparing')),None)


def snapshot():
    tasks=[]
    def add(title,path,phase='',done=None,total=None,waiting=False):
        if not (isinstance(total,(int,float)) and total>0 and isinstance(done,(int,float)) and 0<=done<=total):
            done=total=None
        tasks.append(dict(title=title,path=path,phase=phase or '',done=done,total=total,waiting=waiting))

    with _guard:
        imports=list(_imports.values()) if module_policy.enabled('imports') else []
    queued=0
    for j in imports:
        if j['status'] in ('running','comparing'):
            add(j['album'] or j['name'] or 'Import','/traitement',j['phase'],
                j['progress'] if j['status']=='running' else None,100)
        else:
            queued+=1
    state=lib.state.copy()
    if state.get('indexing'):
        add('Indexation','/library',state['indexing'])
    with organize._guard:
        moving=[r for r in organize._tasks.values() if r.get('running')]
    for r in moving:
        add('Rangement','/maintenance',r['label'],r.get('done'),r.get('total'))
    if state['busy'] and not moving and state['message']!=state.get('indexing'):
        add('Bibliothèque','/library',state['message'])
    current=batch.active
    if batch.running:
        add('Maintenance','/maintenance',batch.message,(current or {}).get('cursor'),
            len((current or {}).get('entries',[])))
    for title,path,r in [('Santé','/maintenance',health_ui.state.copy()),
                         ('ReplayGain','/maintenance',gain_audit.state.copy()),
                         ('Analyse audio','/settings?section=schedule',playlist_audio.status()),
                         ('Découverte','/discovery',discovery.state.copy())]:
        if path=='/discovery' and not module_policy.enabled('discovery'):
            continue
        if r.get('running') or r.get('busy'):
            add(title,path,r.get('message'),r.get('done'),r.get('total'))
    run=ollama_compare._active
    if run:
        add('Comparaison Ollama','/settings?section=intelligence',run['label'],len(run['results']),run['total'])
    if queued:
        add('Imports en attente','/traitement',str(queued)+' en file ou en stabilisation',waiting=True)
    return dict(tasks=tasks,queued=queued)
