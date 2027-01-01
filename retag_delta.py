"""Publish an entire retag album with a durable header journal, or fall back."""
import hashlib
import os
import shutil
import time

import catalog
import flac_fast
import pipeline as m


def sync(path):
    with path.open('rb') as stream:
        os.fsync(stream.fileno())


def persist(job, folder):
    import corrections
    corrections.save(job)
    sync(folder/'journal.json')
    for parent in (folder, folder.parent, folder.parent.parent):
        fd=os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def prepare(plan, work):
    entries=[]
    total=0
    for i,row in enumerate(plan['items']):
        ref=row['target']
        path=catalog.checked(ref)
        if (ref['root']!='archive' or ref['rel']!=row['rel'] or path.suffix.lower()!='.flac'
                or path.stat().st_nlink!=1 or not os.access(path,os.W_OK)):
            return None
        staged=work/row['file']
        try:
            old=flac_fast.read_header(path)
            tagged=flac_fast.read_header(staged)
            new=flac_fast.fit_header(old,tagged)
        except ValueError:
            return None
        total+=len(old)
        if new is None or total>32*1024*1024:
            return None
        before=hashlib.sha256(old)
        after=hashlib.sha256(new)
        audio=hashlib.sha256()
        preview=hashlib.sha256(tagged)
        delta=dict(size=len(old),before=before.hexdigest(),after=after.hexdigest())
        # Derive the two whole-file digests from the verified preview. The writer
        # independently checks the actual source frames before and after the edit.
        with staged.open('rb') as stream:
            stream.seek(len(tagged))
            for block in iter(lambda:stream.read(1024*1024),b''):
                for digest in (audio,before,after,preview):
                    digest.update(block)
        m.require(preview.hexdigest()==row['hash'],'Préparation modifiée')
        delta['audio']=audio.hexdigest()
        entry=dict(root='archive',rel=ref['rel'],dest=ref['rel'],name=plan['name'],
                   albumId=plan['album'],stamp=ref['stamp'],old=before.hexdigest(),
                   new=after.hexdigest(),file=str(i),delta=delta,
                   before={k:v[0] for k,v in row['changes'].items()},
                   updates={k:v[1] for k,v in row['changes'].items()})
        entries.append((entry,old,new,path))
    return entries


def publish(plan,work,progress):
    import corrections
    entries=prepare(plan,work)
    if not entries:
        return False
    directory=corrections.folder()/plan['id']
    directory.mkdir(parents=True)
    job=dict(id=plan['id'],time=time.time(),status='applying',checks=[],
             items=[entry[0] for entry in entries])
    try:
        for i,(entry,old,_,path) in enumerate(entries):
            progress(f'Sauvegarde · {i+1} / {len(entries)}')
            backup=directory/(str(i)+'.header')
            with backup.open('xb') as stream:
                stream.write(old)
                stream.flush()
                os.fsync(stream.fileno())
            m.require(backup.read_bytes()==old,'Sauvegarde incomplète.')
        for ref in plan.get('opusReferences',[]):
            catalog.checked(ref)
        for i,(entry,_,new,path) in enumerate(entries):
            progress(f'Application · {i+1} / {len(entries)}')
            row=plan['items'][i]
            catalog.checked(row['target'])
            def mark_writing():
                # Only allow recovery of a torn header after all preconditions pass.
                catalog.checked(row['target'])
                job['writing']=i
                persist(job,directory)
            delta=entry['delta']
            flac_fast.write_header(path,new,expected_header_hash=delta['before'],
                                   audio_hash=delta['audio'],before_write=mark_writing)
            row['installed']=catalog.stamp(path)
            del job['writing']
        job['status']='applied'
        persist(job,directory)
    except Exception:
        if (directory/'journal.json').exists():
            corrections.restore(job)
        else:
            shutil.rmtree(directory)
        raise
    for row in plan['items']:
        row['differential']=True
    return True
