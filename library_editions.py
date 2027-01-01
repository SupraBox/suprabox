"""Edition evidence for display. Never authorizes writes or rewrites tags."""
from collections import defaultdict
import re


def mastering(f):
    """Distinguish explicitly labelled remasters even under a reused release ID."""
    title = f.get('album', '').casefold()
    if re.search(r'\b(?:re[- ]?master(?:ed|isé|isée)?|remastering)\b', title):
        return ' '.join(title.split()), str(f.get('year') or '')
    return None


def duration_possible(left, right):
    """Upper bound on a one-to-one pairing with the widest align tolerance."""
    i=j=hits=0
    required=.8*max(len(left),len(right))
    while i<len(left) and j<len(right):
        if hits+min(len(left)-i,len(right)-j)<required:
            return False
        if left[i]<right[j]-3:
            i+=1
        elif right[j]<left[i]-3:
            j+=1
        else:
            hits+=1
            i+=1
            j+=1
    return hits>=required


def _layout(rows):
    by_disc=defaultdict(list)
    for f in rows:
        by_disc[f['disc']].append(f)
    issues=set()
    counts={f['discs'] for f in rows}
    if len(counts)!=1 or min(counts)<max(by_disc):
        issues.add('disc-conflict')
    if min(by_disc)<1:
        issues.add('unknown-position')
    if len(by_disc)<max(counts):
        issues.add('missing-disc')
    for tracks in by_disc.values():
        numbers=[f['n'] for f in tracks]
        totals={f['total'] for f in tracks}
        if len(set(numbers))!=len(numbers):
            issues.add('duplicate')
        if min(numbers)<1:
            issues.add('unknown-position')
        if 0 in totals:
            issues.add('unknown-total')
        if len(totals-{0})>1 or (max(totals) and max(numbers)>max(totals)):
            issues.add('total-conflict')
        known={n for n in numbers if n>0}
        if min(numbers)>0 and (len(known)<max(numbers) or len(known)<min(totals)):
            issues.add('missing-track')
    return sorted(issues)


def describe(files):
    variants=defaultdict(list)
    positions=defaultdict(set)
    # Compare matched songs even when one edition uses a different disc layout.
    anchors={f['id']:(f['disc'],f['n']) for f in files if f.get('id')}
    for f in files:
        variants[f.get('release') or '',f['root'],f['codec']].append(f)
        for key in ('recording','trackid'):
            if f.get(key):
                d,n=anchors.get(f.get('row'),(f['disc'],f['n']))
                # Release-track IDs are local to the release, unlike recording IDs.
                scope=(f.get('release') or '') if key=='trackid' else ''
                if key=='recording' or scope:
                    positions[d,n,key,scope].add(f[key])
    conflicts=[dict(disc=d,n=n,field=k,values=sorted(values))
               for (d,n,k,_),values in sorted(positions.items()) if len(values)>1]
    formats=[]
    for (release,root,codec),rows in sorted(variants.items()):
        issues=_layout(rows)
        labels=sorted({f.get('album','') for f in rows})
        formats.append(dict(release=release or None,root=root,codec=codec,labels=labels,
            years=sorted({str(f['year']) for f in rows if f.get('year')}),
            remasterHint=any(re.search(r'\bremaster(?:ed|isé|isée)?\b',s,re.I) for s in labels),
            layout=[sum(f['disc']==d for f in rows) for d in sorted({f['disc'] for f in rows})],
            count=len(rows),issues=issues))
    return dict(variants=formats, conflicts=conflicts,
                distinctReleases=len({f.get('release') for f in files if f.get('release')})>1,
                incomplete=any({'missing-track','missing-disc'}.intersection(v['issues']) for v in formats))
