"""Early import decisions never authorize publication or replacement."""
import module_policy
import json
import performance
import shutil
import zipfile
from flask import abort, request
import duplicates
import library_ui as lib
import pipeline as m

PAUSED='precheck'


# Only the read-only administrator history uses this snapshot. Queue mutations,
# comparison and publication always fetch fresh records, including private fields.
_history = None
_MAX_HISTORY = 8 * 1024**2


def queue_rows(db,lock,history=False):
    global _history
    with lock, performance.measure('sqlite'):
        if history:
            # data_version covers other connections, total_changes this connection.
            revision=(db,db.total_changes,db.execute('PRAGMA data_version').fetchone()[0])
            cacheable=not db.in_transaction
            hit=cacheable and _history is not None and _history[0]==revision
            performance.cache('import_history',hit)
            if hit:
                return _history[1]
        rows=db.execute('SELECT data FROM jobs ORDER BY rowid DESC').fetchall()
    # Do not keep the queue lock during JSON decoding or filesystem checks.
    if not history:
        return [json.loads(raw) for raw, in rows]
    result=[]
    for raw, in rows:
        item=json.loads(raw)
        item.pop('stamp',None)
        item.pop('zipStamp',None)
        item['hashes']=bool(item.get('hashes'))
        result.append(item)
    with lock:
        if cacheable and not db.in_transaction and db.total_changes==revision[1] and sum(len(r[0]) for r in rows)<=_MAX_HISTORY:
            _history=revision,result
    return result


def queue_item(db,lock,key):
    with lock, performance.measure('sqlite'):
        row=db.execute('SELECT data FROM jobs WHERE id=?',(key,)).fetchone()
    if row:
        job=json.loads(row[0])
        if job.get('id')==key:
            return job


def pause(job,save,tagged,planned,resume):
    if not lib.data['time'] or lib.data.get('partial'):
        save(phase='Recherche des éditions déjà présentes')
        lib.refresh()
    if not lib.albums:
        return False
    matches=duplicates.detect(tagged,lib.albums,save,'FLAC')
    hits=[hit for hit in matches if hit['confirmed']==hit['total'] or
          (hit['release'] and hit['release']==hit['newRelease'])]
    if not hits:
        return False
    version=duplicates.token([job['stamp'],planned,hits])
    if resume==version:
        return False
    m.require(m.stamp(m.job_source(job))==job['stamp'],'Source modifiée. Relance l’analyse.')
    save(status=PAUSED,phase='Doublon possible · avant encodage',progress=10,
         earlyMatches=hits,earlyVersion=version,earlyPath=planned)
    return True


def register(app,jobs,save_job,lock,wake):
    @app.post('/import/decision/<action>/<id>')
    def decide_import(action,id):
        with lock:
            if not module_policy.enabled('imports'):
                abort(403)
            job=next((j for j in jobs() if j['id']==id),None)
            if not job or job.get('submitted'):
                abort(409)
            if action=='start':
                if job['status']!='waiting':
                    abort(409)
            elif (action not in ('encode','skip') or job['status']!=PAUSED or
                  request.form.get('version')!=job['earlyVersion']):
                abort(409)
            src=m.job_source(job)
            try:
                if m.stamp(src)!=job['stamp']:
                    return 'Source modifiée. Actualise la liste des imports.',409
                if src.is_file() and src.suffix.lower()=='.zip' and not zipfile.is_zipfile(src):
                    return 'ZIP incomplet. Attends la fin de la copie ou vérifie l’archive.',409
            except (OSError,ValueError):
                return 'Source indisponible. Vérifie le dossier d’entrée.',409
            if action=='skip':
                shutil.rmtree(m.bulk()/'work'/id,ignore_errors=True)
                save_job(job,status='ignored',phase='Écarté avant encodage · source conservée')
            else:
                save_job(job,status='queued',manual=True,progress=0,
                         phase='Encodage demandé' if action=='encode' else 'Analyse immédiate demandée',
                         resumeCheck=job['earlyVersion'] if action=='encode' else None)
        wake.set()
        return '',204
