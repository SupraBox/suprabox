"""Offline validation of exported SupraBox Ollama comparisons. No HTTP client."""
import argparse
import json
import math
from pathlib import Path
from statistics import median
from playlist_bench import CASES


def require(value,message):
    if not value:
        raise ValueError(message)


def summarize(runs):
    require(len(runs)>=3,'Au moins trois séries indépendantes sont nécessaires.')
    models = runs[0]['models']
    require(isinstance(models,list) and 1<=len(models)<=3 and all(isinstance(m,str) and m for m in models)
            and len(set(models))==len(models),'Modèles invalides.')
    pairs = [(m,c['case']) for m in models for c in CASES]
    ids = set()
    fingerprints = {}
    groups = [[] for _ in pairs]
    for run in runs:
        require(run['status']=='done' and run['protocol']==1 and run['models']==models
                and run['total']==len(pairs)==len(run['results']),'Séries incompatibles ou incomplètes.')
        require(run['id'] and run['id'] not in ids,'Même série utilisée deux fois.')
        ids.add(run['id'])
        for i,row in enumerate(run['results']):
            model,case = pairs[i]
            require((row['model'],row['case'])==(model,case),'Ordre des essais différent.')
            require(type(row['loadedBefore']) is bool and row['loadedBefore']==(i%len(CASES)!=0),
                    'Résidence inconnue ou différente du protocole.')
            digest = row.get('digest')
            require(isinstance(digest,str) and digest and fingerprints.setdefault(model,digest)==digest,
                    'Empreinte de modèle absente ou différente.')
            require(type(row['success']) is bool and type(row['valid']) is bool
                    and (not row['success'] or row['valid']),'Statut incohérent.')
            groups[i].append(row)
    result = []
    for (model,case),rows in zip(pairs,groups):
        metrics = {}
        for key in ('elapsedMs','loadMs','promptMs','evalMs','tokensPerSecond','vramBytes','sizeBytes'):
            values = [r.get(key) for r in rows]
            metrics[key] = median(values) if all(type(v) in (float,int) and math.isfinite(v) and v>=0
                                                for v in values) else None
        result.append(dict(model=model,case=case,loadedBefore=rows[0]['loadedBefore'],
                           successes=sum(r['success'] for r in rows),valid=sum(r['valid'] for r in rows),
                           medians=metrics))
    return dict(models=models,digests=fingerprints,series=len(ids),results=result)


def report(before,after=None):
    base = summarize(before)
    if after is None:
        return dict(before=base)
    other = summarize(after)
    require(not {r['id'] for r in before}.intersection(r['id'] for r in after),'Exports réutilisés.')
    require(all(base[k]==other[k] for k in ('models','digests','series')),'Références incompatibles.')
    changes = []
    for old,new in zip(base['results'],other['results']):
        valid = old['successes']==new['successes']==len(before)
        delta = {}
        for k in ('elapsedMs','loadMs','promptMs','evalMs','tokensPerSecond'):
            a,b = old['medians'][k],new['medians'][k]
            delta[k] = round(b-a,3) if valid and a is not None and b is not None else None
        changes.append(dict(model=old['model'],case=old['case'],loadedBefore=old['loadedBefore'],delta=delta))
    return dict(before=base,after=other,changes=changes)


if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--before',nargs='+',required=True,type=Path)
    parser.add_argument('--after',nargs='+',type=Path)
    args = parser.parse_args()
    def read(paths):
        return [json.loads(p.read_text(encoding='utf-8')) for p in paths]
    try:
        print(json.dumps(report(read(args.before),read(args.after) if args.after else None),
                         indent=2,ensure_ascii=False,allow_nan=False))
    except (ValueError,TypeError,KeyError,OSError,OverflowError,AttributeError) as exc:
        parser.error(str(exc))
