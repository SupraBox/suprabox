"""Receive bounded chunks, then expose a complete ZIP or lossless file to the existing scanner."""
import os
import re
import stat
import time
import threading
import uuid
import zipfile
from flask import request, jsonify
import pipeline as m

CHUNK = 4 * 1024**2
LIMIT = 12 * 1024**3
lock = threading.Lock()


def register(app,wake):
    @app.post('/import/zip')
    def transfer():
        if not os.access(m.INBOX,os.W_OK):
            return 'Entrée en lecture seule. Vérifie INPUT_ACCESS et les droits du dossier.',403
        body=request.get_json()
        if not isinstance(body,dict):
            return 'Dépôt invalide.',400
        name=body.get('name')
        size=body.get('size')
        if (not isinstance(name,str) or not re.fullmatch(r'[^.\x00-\x1f/\\][^\x00-\x1f/\\]*\.(?:zip|flac|m4a|wav|aiff?)',name,re.I)
                or len(name.encode())>250 or type(size)!=int or not 0<size<=LIMIT):
            return 'Choisis un ZIP ou un fichier audio sans perte de 12 Gio maximum.',400
        if os.path.lexists(m.INBOX/name):
            return 'Une entrée porte déjà ce nom.',409
        with lock:
            for path in m.INBOX.glob('.suprabox-*.part'):
                if re.fullmatch(r'\.suprabox-[a-f0-9]{32}\.part',path.name) and path.lstat().st_mtime<time.time()-86400:
                    path.unlink(missing_ok=True)
            token=uuid.uuid4().hex
            path=m.INBOX/('.suprabox-'+token+'.part')
            try:
                path.touch(mode=0o600,exist_ok=False)
                sessions[token]=(name,size,0,time.time())
                for k,v in list(sessions.items()):
                    if v[3]<time.time()-86400:
                        sessions.pop(k)
            except OSError:
                return 'Création impossible dans /inbox.',403
        return jsonify(id=token,chunk=CHUNK)

    sessions={}

    @app.post('/import/zip/<token>')
    def append(token):
        if (request.content_length or 0)>CHUNK:
            return 'Bloc trop volumineux.',413
        request.max_content_length=CHUNK
        data=request.get_data()
        with lock:
            if token not in sessions:
                return 'Transfert expiré. Recommence le dépôt.',404
            name,size,offset,_=sessions[token]
            path=m.INBOX/('.suprabox-'+token+'.part')
            keep=False
            try:
                if request.args.get('cancel')=='1':
                    return '',204
                if request.args.get('offset',type=int)!=offset or not data or offset+len(data)>size:
                    return 'Bloc incomplet ou hors séquence.',409
                with os.fdopen(os.open(path,os.O_WRONLY|os.O_APPEND|os.O_NOFOLLOW),'ab') as out:
                    info=os.fstat(out.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size!=offset or info.st_nlink!=1:
                        return 'Transfert modifié.',409
                    out.write(data)
                    offset+=len(data)
                    if offset==size:
                        out.flush()
                        os.fsync(out.fileno())
                if offset<size:
                    sessions[token]=(name,size,offset,time.time())
                    keep=True
                    return '',202
                if name.lower().endswith('.flac'):
                    with path.open('rb') as source:
                        if source.read(4)!=b'fLaC':
                            return 'Fichier FLAC illisible.',400
                elif name.lower().endswith('.zip'):
                    m.zip_discs(path)
                else:
                    fmt,_,codecs=m.import_lossless.FORMATS[os.path.splitext(name)[1].lower()]
                    try:
                        m.import_lossless.probe(path,fmt,codecs)
                    except m.import_lossless.ERRORS:
                        return 'Codec ou durée non valide.',400
                os.link(path,m.INBOX/name,follow_symlinks=False)
                wake.set()
                return '',201
            except FileExistsError:
                return 'Nom déjà utilisé. Aucun fichier remplacé.',409
            except (zipfile.BadZipFile,NotImplementedError):
                return 'ZIP illisible ou incomplet.',400
            except ValueError as exc:
                return str(exc),400
            except OSError:
                return 'Écriture impossible. Vérifie les droits, les liens physiques et l’espace disponible.',507
            finally:
                if not keep:
                    sessions.pop(token,None)
                    path.unlink(missing_ok=True)
