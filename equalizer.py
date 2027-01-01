"""Profile hints for indexed tracks. Never open audio files on the playback path."""
import re
import unicodedata
from flask import Blueprint, abort, jsonify
import library_ui
import module_policy
import playlist_audio
from collections import Counter
from statistics import median
from pathlib import Path
from flask import request

bp = Blueprint('equalizer', __name__)
GENRES = {
    'reggae': r'reggae|dub reggae|roots reggae|dancehall',
    'variety': r'variete(?:s)?(?: francaise[s]?)?|french music|musique francaise|ye ye',
    'latin': r'reggaeton|reggaeton latino|latin urban|urbano latino',
    'afro': r'afro ?beats?|afro ?pop|afro ?fusion',
    'world': r'world(?: music)?|musiques? du monde|neo trad|traditionnel(?:le)?',
    'pop': r'pop|synthpop|electropop|dream pop|indiepop',
    'alternative': r'alternatif|alternative|alternativa|indie|independant|independante',
    'rnb': r'r ?(?:and |et )?b|rhythm (?:and )?blues|soul|neo ?soul',
    'metal': r'metal|metalcore|deathcore|hardcore punk',
    'rap': r'hip ?hop|rap|trap|drill|grime',
    'electro': r'electro(?:nic|nique|nica)?|french touch|house|techno|trance|edm|dubstep|drum (?:and )?bass|dance',
    'voice': r'chanson(?: francaise)?|singer songwriter|vocal|spoken word|audiobook',
    'acoustic': r'acoustic|acoustique|folk|classical|classique|orchestral|jazz|chamber music',
    'rock': r'rock|punk|grunge|shoegaze|britpop',
}


# Only break ties between compatible families. One vote per distinct tag.
RELATED=(set(('rock','pop','alternative','variety','voice','acoustic')),
         set(('rap','rnb','pop','afro','latin','reggae')),
         set(('electro','pop','alternative','rnb')),
         set(('world','acoustic','voice','variety')))
BROAD={'alternative','world','variety'}


def classification(record):
    choices = {}
    votes=Counter()
    seen=set()
    for raw in record.get('genres') or [record.get('genre')]:
        if not isinstance(raw, str):
            continue
        words = unicodedata.normalize('NFKD',raw[:100].casefold()).encode('ascii','ignore').decode()
        words = re.sub('[^a-z0-9]+',' ',words).strip()
        if words in seen:
            continue
        seen.add(words)
        for key, pattern in GENRES.items():
            if re.search(r'\b(?:'+pattern+r')\b',words):
                choices[key] = raw[:64]
                votes[key]+=1
    if len(choices)>1:
        choices.pop('alternative',None)
    if 'metal' in choices:
        choices.pop('rock',None)
    if 'acoustic' in choices:
        choices.pop('world',None)
    if len(choices)==1:
        k,g=next(iter(choices.items()))
        return k,g,k in BROAD
    if choices and any(set(choices)<=family for family in RELATED):
        ranked=sorted(choices,key=votes.get,reverse=True)
        if votes[ranked[0]]>votes[ranked[1]]:
            k=ranked[0]
            return k,choices[k],True
        if set(choices)<={'rnb','pop','rap'} and 'rnb' in choices:
            return 'rnb',choices['rnb'],True
        if set(choices)<={'variety','voice','pop','rock'} and 'voice' in choices:
            return 'voice',choices['voice'],True
    # Preserve previously unambiguous combinations such as pop rock.
    if 'pop' in choices and 'rnb' not in choices:
        choices.pop('pop')
        if len(choices)==1:
            k,g=next(iter(choices.items()))
            return k,g,True
    return 'neutral','',False


def classify(record):
    return classification(record)[:2]


def album_files(index,f):
    """Same indexed edition and format. Decline ambiguous or duplicate positions."""
    if not f.get('album') or not f.get('artist') or not f.get('codec'):
        return [f]
    fields=('root','codec','release','artist','album','year')
    identity=tuple(f.get(k) for k in fields)
    rows=[r for r in index.values() if r.get('root')==f['root'] and r.get('codec')==f['codec']
          and r.get('album')==f['album'] and tuple(r.get(k) for k in fields)==identity]
    if not f.get('release'):
        rows=[r for r in rows if Path(r['rel']).parent==Path(f['rel']).parent]
    if any(not r.get('n') for r in rows) or len({(r.get('disc'),r['n']) for r in rows})!=len(rows):
        return [f]
    return sorted(rows,key=lambda r:(r.get('disc') or 1,r['n']))


def analyze(rows):
    hits=playlist_audio.cached_many(rows)
    votes=Counter()
    tags={}
    soft=Counter()
    for r in rows:
        k,g,uncertain=classification(r)
        soft[k]+=int(uncertain)
        if k!='neutral':
            votes[k]+=1
            tags.setdefault(k,Counter())[g]+=1
    total=len(rows)
    preset,n=next(iter(votes.most_common(1)),('neutral',0))
    genre=''
    confidence='low'
    if n*3>=total*2:
        genre=tags[preset].most_common(1)[0][0]
        confidence='medium' if soft[preset]*2>=n or n*5<total*4 else 'high'
    else:
        preset='neutral'
    def metric(name,limit):
        values=[]
        for r in rows:
            v=hits.get(r['id']) or {}
            x=(v.get('balance') or {}).get(name) if name in ('bass','upper') else v.get(name)
            if type(x) in (float,int) and 0<=x<=limit:
                values.append(x)
        if len(values)*2>total:
            return round(median(values),4)
    bass,upper=metric('bass',1),metric('upper',1)
    if preset=='neutral' and ((bass or 0)>.49 or (upper or 0)>.09):
        preset='spectral'
    return dict(preset=preset,genre=genre,confidence=confidence,tracks=total,
                bpm=metric('bpm',400),energy=metric('energy',100),bass=bass,upper=upper)


@bp.get('/api/player/eq/<fid>')
def hints(fid):
    if not module_policy.enabled('equalizer'):
        abort(404)
    index=library_ui.data['files']
    f=index.get(fid)
    if not f or f.get('root') not in ('archive','library'):
        abort(404)
    album=request.args.get('scope')=='album'
    rows=album_files(index,f) if album else [f]
    result=analyze(rows)
    if album:
        result['members']=[r['id'] for r in rows]
    return jsonify(result)


@bp.route('/api/player/eq-profiles',methods=['GET','POST'])
def profiles():
    """Only explicit saves sync across browsers. Device selection is local."""
    import accounts
    import json
    from flask import g,request
    if not module_policy.enabled('equalizer'):
        abort(404)
    uid=g.access_user['id']
    change=request.method=='POST'
    with accounts._db(change) as db:
        if change:
            request.max_content_length=4096
            body=request.get_json(silent=True)
            if not isinstance(body,dict):
                abort(400)
            name=body.get('name')
            if not isinstance(name,str) or not name.isprintable() or not 1<=len(name)<=64 or name!=name.strip():
                abort(400)
            if set(body)=={'name','action'} and body['action']=='remove':
                db.execute('DELETE FROM eq_profiles WHERE uid=? AND name=?',(uid,name))
            elif set(body)=={'name','action','bands','intensity'} and body['action']=='save':
                bands,level=body['bands'],body['intensity']
                if (type(level) is not int or not 0<=level<=100 or not isinstance(bands,list) or
                        len(bands)!=10 or any(type(n) not in (int,float) or not -6<=n<=6 for n in bands)):
                    abort(400)
                if db.execute('SELECT COUNT(*) FROM eq_profiles WHERE uid=?',(uid,)).fetchone()[0]>=40:
                    abort(409)
                if not db.execute('INSERT OR IGNORE INTO eq_profiles VALUES(?,?,?,?)',
                                  (uid,name,json.dumps(bands),level)).rowcount:
                    abort(409)
            else:
                abort(400)
        rows=db.execute('SELECT * FROM eq_profiles WHERE uid=? ORDER BY name COLLATE NOCASE',(uid,))
        return jsonify(profiles=[dict(name=r['name'],bands=json.loads(r['bands']),intensity=r['intensity']) for r in rows])
