"""Offline selection on normalized, permission-checked snapshots. No external I/O."""
from collections import Counter
import re
import time
from functools import lru_cache
import unicodedata

# Accepted genres, required trait (one of), energy targets by third, explanation.
RULES = {
    "Rap d’anthologie": ({"rap", "hip-hop"}, {"classic"}, (55, 75, 60), "Rap reconnu comme classique"),
    "Rap vénère": ({"rap", "hip-hop"}, {"aggressive"}, (78, 93, 85), "Rap agressif à forte énergie"),
    "Hip-hop moderne": ({"hip-hop", "rap"}, {"trap", "drill", "modern"}, (58, 80, 65), "Production hip-hop contemporaine"),
    "Métal et Rock": ({"metal", "rock"}, {"riff", "heavy"}, (65, 90, 72), "Genre métal ou rock marqué"),
    "Rock alternatif": ({"alternative rock", "indie rock", "rock"}, {"alternative", "indie", "grunge"}, (52, 75, 48), "Esthétique rock alternative"),
    "Détente": (set(), set(), (48, 40, 32), "Énergie douce et sans agressivité marquée"),
    "Danse": (set(), set(), (65, 82, 72), "Pulsation marquée pour danser"),
    "Sur la route": (set(), set(), (52, 72, 56), "Rythme régulier pour le trajet"),
    "Noël": (set(), set(), (48, 65, 45), "Noël dans le titre, le genre ou l’album"),
    "Sport": (set(), {"steady"}, (72, 90, 75), "Pulsation régulière et énergie soutenue"),
    "Route en famille": (set(), set(), (55, 68, 45), "Version validée pour le trajet familial"),
    "Électro / French Touch": ({"electro", "house", "french touch"}, {"groove", "filtered", "disco"}, (60, 82, 70), "Groove électronique"),
    "Chanson à texte": ({"chanson", "folk", "pop"}, {"story", "poetry"}, (40, 60, 35), "Texte narratif ou poétique"),
    "Pop actuelle": ({"pop"}, set(), (58, 77, 62), "Pop de sortie récente"),
}


MIX = 'Sélection de ma bibliothèque'
PREFIX = 'Genre · '


# Canonical, bounded names survive saving and rotation like other themes.
BLEND = 'Mix · '
STYLES = {
    'Pop': ('pop',), 'Variété française': ('variete francaise','varietes francaises',
        'chanson francaise','chansons francaises','french chanson','french pop','pop francaise',
        'variete fr','chanson fr','nouvelle scene francaise'),
    'Rock': ('rock',), 'Rap': ('rap','hip hop','hiphop'), 'Rap hardcore': ('rap hardcore','hardcore rap','hip hop hardcore','hardcore hip hop'),
    'Jazz': ('jazz',), 'Électro': ('electro','electronic','electronique'),
    'Métal': ('metal',), 'Folk': ('folk',), 'Soul': ('soul',), 'Reggae': ('reggae',),
}

@lru_cache(maxsize=128)
def blend_parts(name):
    if not name.startswith(BLEND):
        return None
    if len(name)>80:
        raise ValueError('Mix trop long.')
    positive, sep, negative = name[len(BLEND):].partition(' · sans ')
    include = tuple(positive.split(' + '))
    exclude = tuple(negative.split(' + ')) if sep else ()
    all_styles = include + exclude
    if (not 1 <= len(include) <= 4 or len(exclude)>3 or len(all_styles)<2
            or len(set(all_styles))!=len(all_styles) or not set(all_styles)<=STYLES.keys()):
        raise ValueError('Combinaison de genres invalide.')
    return include, exclude


def blend_styles(parts, track):
    labels = set()
    for raw in track.get('genres', ()):
        plain = unicodedata.normalize('NFKD',raw.casefold())
        plain = ''.join(c for c in plain if not unicodedata.combining(c))
        labels.update(' '.join(x.replace('-', ' ').split()) for x in re.split(r'[,;/|]',plain))
    words = set(' '.join(labels).split())
    rap = 'rap' in words or bool(labels.intersection(('hip hop','hiphop')))
    def matches(style):
        if style=='Rap hardcore' and rap and 'hardcore' in words:
            return True
        if style=='Rap' and rap:
            return True
        return any(g in labels or g in words for g in STYLES[style])
    include, exclude = parts
    if any(map(matches,exclude)):
        return ()
    return tuple(filter(matches,include))


def rule(name):
    if name in RULES:
        return RULES[name]
    if blend_parts(name):
        return set(), set(), (50, 70, 50), name
    if name == MIX:
        return set(), set(), (50, 70, 50), 'Titre disponible dans ta bibliothèque'
    if name.startswith(PREFIX):
        style = name[len(PREFIX):]
        if 1 <= len(style) <= 64 and style.isprintable() and style.strip() == style:
            return set(), set(), (50, 70, 50), 'Genre de la bibliothèque · ' + style
    raise ValueError('Ambiance inconnue.')


METAL_ROCK = 'Métal et Rock'
_HARD_ROCK = {'hard rock','hardrock','heavy rock','stoner rock','garage rock',
              'punk rock','rock hard','rock stoner','grunge','post grunge'}
_METAL = {'metalcore','metal core','deathcore','death core','grindcore','djent',
          'nu metal','numetal','heavy metal','metal industriel','metal alternatif',
          'metal progressif','metal symphonique','metal extreme','metal melodique'}


def rock_evidence(track):
    """Lower tiers rank first. Describe only supplied genres, annotations or measures."""
    genres = set(track.get('declaredGenres',track.get('genres',())))
    tags = set(track.get('traits',()))
    precise = sorted(g for g in genres if g in _HARD_ROCK or g in _METAL
                     or g.endswith((' metal',' metalcore',' deathcore')))
    if precise:
        return 0, 'Genre indiqué · '+precise[0]
    # Never turn a compound or mixed pop/rock tag into evidence of hard rock.
    if genres & {'pop','chanson','variete','variete francaise','folk','country'}:
        return None
    if 'metal' in genres:
        if tags & {'riff','heavy'}:
            return 0, 'Métal · '+('riffs indiqués' if 'riff' in tags else 'trait heavy indiqué')
        return 1, 'Genre indiqué · métal'
    rock = genres & {'rock','alternative rock','rock alternatif','progressive rock',
                     'rock progressif','classic rock','indie rock','rock alternatif francais'}
    if rock and tags & {'riff','heavy'}:
        return 0, 'Rock · '+('riffs indiqués' if 'riff' in tags else 'trait heavy indiqué')
    if genres=={'rock'} and (track.get('energy') or 0)>=70 and 'steady' in tags and 'breaks' not in tags:
        return 2, 'Rock · énergie soutenue et pulsation régulière'
    return None


def fallback(name, track):
    # Evidence for a broader match, never a claim about a song's reputation or lyrics.
    genres=set(track.get('genres', ()))
    if name=='Rap d’anthologie':
        return 'Rap de catalogue · année et genre, statut de classique non confirmé'
    if name=='Hip-hop moderne':
        return 'Rap ou hip-hop récent'
    if name==METAL_ROCK:
        evidence = rock_evidence(track)
        return evidence[1] if evidence and evidence[0]==2 else None
    if name=='Électro / French Touch':
        return 'Genre électronique ou house'
    if name=='Chanson à texte' and 'chanson' in genres:
        return 'Genre chanson · paroles à confirmer'
    if name=='Rap vénère' and (track.get('energy') or 0)>=85:
        return 'Rap à très forte énergie mesurée'
    return None


def eligible(name, track, year, *, matched=None):
    if blend_parts(name) and not (matched if matched is not None else blend_styles(blend_parts(name),track)):
        return False
    genres, traits, _, _ = rule(name)
    if name.startswith(PREFIX) and name[len(PREFIX):] not in track.get('styles', ()):
        return False
    tags = set(track.get("traits", []))
    if name==METAL_ROCK:
        if not rock_evidence(track):
            return False
    elif genres and not genres.intersection(track.get("genres", [])):
        return False
    elif traits and not traits.intersection(tags) and not fallback(name,track):
        return False
    if tags & {"skit", "spoken intro"}:
        return False
    # A reissue can establish a minimum age, never the recency of the recording.
    date=track.get("originalYear")
    if not date and name=="Rap d’anthologie":
        date=track.get('releaseYear')
    age = year - (date or 0)
    energy = track.get("energy")
    if energy is not None and not 0 <= energy <= 100:
        return False
    if name == "Rap d’anthologie":
        return 12 <= age < 150
    if name == "Hip-hop moderne":
        return 0 <= age <= 6
    if name == "Pop actuelle":
        return 0 <= age <= 2
    if name == "Rap vénère":
        return energy is not None and energy >= 75
    if name == "Noël":
        labels = (track.get('title') or '', track.get('album') or '', *track.get('genres', ()))
        return any(re.search(r"\b(?:no[eë]l|christmas|x[ -]?mas)\b", label, re.I) for label in labels)
    if name == "Détente":
        return energy is not None and energy <= 53 and not tags & {"aggressive","heavy"}
    if name == "Danse":
        return energy is not None and energy >= 58 and bool(tags & {"steady","disco","groove"}) and "breaks" not in tags
    if name == "Sur la route":
        return energy is not None and 40 <= energy <= 85 and "steady" in tags and "breaks" not in tags
    if name == "Sport":
        return energy is not None and energy >= 70 and "breaks" not in tags
    if name == "Route en famille":
        return (track.get("familyApproved") is True and track.get("explicit") is not True
                and energy is not None and energy <= 80)
    if name == "Chanson à texte":
        return "instrumental" not in tags
    return True


def keys(t):
    # A shared recording, curated version group or matching artist/title is enough.
    if not t.get("artist") or not t.get("title"):
        return {(k,t[k]) for k in ("recordingId","versionGroup") if t.get(k)}
    title = re.sub(r"\s*[(\[](?:live|remaster(?:ed)?|radio edit|clean|explicit)\b[^)\]]*[)\]]$",
                   "", t["title"].casefold()).strip()
    result = {("title", t["artist"].strip().casefold(), title)}
    for field in ("recordingId", "versionGroup"):
        if t.get(field):
            result.add((field, t[field]))
    return result


def version_groups(tracks):
    """Connect aliases transitively, even when the bridging file is unavailable."""
    parents, aliases = {}, {}

    def root(fid):
        while parents[fid] != fid:
            parents[fid] = parents[parents[fid]]
            fid = parents[fid]
        return fid

    for track in tracks:
        fid = track.get("fileId")
        if not fid:
            continue
        if fid in parents:
            raise ValueError("Identifiant de fichier ambigu")
        parents[fid] = fid
        for key in keys(track):
            other = aliases.setdefault(key, fid)
            parents[root(other)] = root(fid)
    return {f:root(f) for f in parents}


def preference(t, profile, seeds):
    fid = t["fileId"]
    if fid in profile.get("favorites", ()):
        return 6, "Favori"
    if fid in profile.get("examples", ()):
        return 5, "Titre exemple"
    plays = profile.get("plays", {}).get(fid, 0)
    if plays > 0:
        return min(3, plays), "Déjà écouté"
    if any(t["artist"].casefold() == s["artist"].casefold() or
           set(t.get("traits", ())).intersection(s.get("traits", ())) and
           set(t.get("genres", ())).intersection(s.get("genres", ())) for s in seeds):
        return 2, "Proche d’un titre exemple"
    return 0, "Découverte"


def candidates(profiles, tracks, excluded=()):
    if not profiles:
        raise ValueError('Choisis un profil.')
    ids = sorted(profiles)
    if len(ids) > 1 and any(set(p.get("consent", ())) != set(ids) for p in profiles.values()):
        raise ValueError("Accord de chaque profil requis pour ce groupe")
    tracks = list(tracks)
    available = set.intersection(*(set(p.get("available", ())) for p in profiles.values()))
    library = {t["fileId"]: t for t in tracks if t.get("fileId") in available
               and t.get("playable") is True and t.get("durationMs", 0) > 0
               and t.get("title") and t.get("artist")}
    blocked = set(excluded)
    for p in profiles.values():
        blocked.update(p.get("rejected", ()))
    identities = version_groups(tracks)
    used = {identities[f] for f in blocked if f in identities}
    return library, identities, used


def suggestions(profiles, tracks, year):
    """Count distinct recordings with the same visibility and vetoes as preview."""
    library, identities, used = candidates(profiles, tracks)
    groups = {}
    rock_backups = set()
    preferred = set()
    for fid, t in library.items():
        key = identities[fid]
        if key in used or not eligible(MIX, t, year):
            continue
        if any(fid in p.get('favorites', ()) or p.get('plays', {}).get(fid, 0) > 0
               for p in profiles.values()):
            preferred.add(key)
        groups.setdefault(MIX, set()).add(key)
        for name in RULES:
            if eligible(name, t, year):
                if name==METAL_ROCK and fallback(name,t):
                    rock_backups.add(key)
                    continue
                groups.setdefault(name, set()).add(key)
        for style in t.get('styles', ()):
            groups.setdefault(PREFIX + style, set()).add(key)
    if METAL_ROCK in groups:
        core = groups[METAL_ROCK]
        # Count only the supported fraction of broader recordings.
        extra = sorted(rock_backups-core, key=lambda k:(k not in preferred,k))
        core.update(extra[:len(core)//4])
    all_keys = groups.pop(MIX, set())
    if not all_keys:
        return []
    minimum = min(3, len(all_keys))
    themes = {name: keys for name, keys in groups.items() if len(keys) >= minimum or name in ('Noël','Sport','Sur la route','Détente','Danse')}
    # Avoid a genre that simply repeats a more specific suggestion.
    seen = {frozenset(keys) for name, keys in themes.items()
            if name in RULES and RULES[name][0]}
    result = []
    def priority(name):
        keys = themes[name]
        return (-len(keys & preferred), -len(keys), name.startswith(PREFIX), name)
    for name in sorted(themes, key=priority):
        keys = frozenset(themes[name])
        if name.startswith(PREFIX):
            if keys in seen:
                continue
            seen.add(keys)
        result.append(dict(name=name, count=len(keys)))
    # Keep actionable themes even in libraries with many more popular genres.
    reserved = {r['name'] for r in result if r['name'] in ('Noël','Sport','Sur la route','Détente','Danse')}
    others = [r['name'] for r in result if r['name'] not in reserved]
    keep = reserved.union(others[:16-len(reserved)])
    result = [r for r in result if r['name'] in keep]
    if not result or len(all_keys) > max(row['count'] for row in result):
        result.append(dict(name=MIX, count=len(all_keys)))
    return result


def preview(name, profiles, tracks, *, year, count=20, excluded=(), order=None, pinned=(), prior=None, discovery=50, dated=False):
    """Return a fresh draft. An explicit order can trim or rearrange this selection."""
    if not isinstance(name, str) or not profiles or not 1 <= count <= 150:
        raise ValueError("Intention, profils ou longueur invalides")
    _, required, targets, reason = rule(name)
    library, identities, used = candidates(profiles, tracks, excluded)
    ids = sorted(profiles)
    warnings = []
    result = dict(name=name, profileIds=ids, tracks=[], warnings=warnings)
    parts = blend_parts(name)
    matched = {}
    pool = []
    for f,t in library.items():
        if identities[f] in used:
            continue
        styles = blend_styles(parts,t) if parts else None
        if eligible(name,t,year,matched=styles):
            pool.append(t)
            if parts:
                matched[f] = styles
    balance = Counter()
    if parts:
        present = {g for styles in matched.values() for g in styles}
        for genre in parts[0]:
            if genre not in present:
                warnings.append(f"Aucun titre compatible pour {genre}.")
    evidence = {}
    if name==METAL_ROCK:
        evidence = {t['fileId']:rock_evidence(t) for t in pool}
        broader = {fid:label for fid,(tier,label) in evidence.items() if tier==2}
    else:
        broader={t['fileId']:fallback(name,t) for t in pool
                 if required and not required.intersection(t.get('traits',()))}
    by_id = {t["fileId"]: t for t in pool}
    if (len(pinned)>count or not set(pinned)<=by_id.keys()
            or len({identities[f] for f in pinned})!=len(pinned)):
        raise ValueError("Épingle indisponible, exclue, en double ou hors thème")
    if name=="Route en famille" and len(pool)<count:
        warnings.append("Seules les versions validées pour la famille et d’énergie connue sont proposées.")
    rotating = prior is not None
    if rotating:
        if type(discovery)!=int or not 0<=discovery<=100:
            raise ValueError("Découverte attendue entre 0 et 100.")
        prior_ids = {row["fileId"] for row in prior}
        old_keys = set().union(*(keys(row) for row in prior))
        known = {identities[f] for f,t in by_id.items() if f in prior_ids or keys(t) & old_keys}
        recent = {identities[f] for p in profiles.values() for f in p.get("recent",()) if f in identities}
        now = time.time()
        fresh = {f for f,t in by_id.items() if t.get("added") and 0<=now-t["added"]<30*86400}
        goal = ((count-len(pinned))*discovery+50)//100
        introduced = 0
    scores = {}
    for uid, p in profiles.items():
        seeds = [library[f] for f in p.get("examples", ()) if f in library and identities[f] not in used]
        scores[uid] = {t["fileId"]: preference(t, p, seeds) for t in pool}
    if any(not any(v for v, _ in table.values()) for table in scores.values()):
        warnings.append("Affinités insuffisantes pour au moins un profil. Ajouter des titres exemples.")
    coverage, artists = Counter(), Counter()
    previous = None
    widened = 0
    for i in range(count):
        target = targets[min(2, 3*i//count)]
        floor = min(coverage[u] for u in ids)

        def rank(t):
            values = [scores[u][t["fileId"]][0] for u in ids]
            benefit = sum(v/(1+coverage[u]) for u, v in zip(ids, values))
            energy = t.get("energy")
            distance = abs(energy-target) if energy is not None else 50
            underserved = sum(v > 0 and coverage[u] == floor for u,v in zip(ids,values))
            fid = t["fileId"]
            base = (-underserved, -benefit, artists[t["artist"].casefold()], fid in broader, distance, fid)
            tier = evidence[fid][0] if evidence else 0
            if not rotating:
                return (tier,*base)
            new = identities[fid] not in known
            # Spread discoveries through the sequence. Fall back to the other pool if needed.
            want_new = introduced*(count-len(pinned)) < goal*(i-len(pinned)+1)
            return (bool(evidence) and fid in broader, new!=want_new, tier,
                    identities[fid] in recent, -underserved,
                    -(benefit + (2 if new and fid in fresh else 0)), *base[2:])

        if i<len(pinned):
            options = [by_id[pinned[i]]]
        else:
            options = [t for t in pool if identities[t["fileId"]] not in used
                       and t["artist"].casefold() != previous and artists[t["artist"].casefold()] < 2]
            if not options and dated and name=="Rap d’anthologie":
                options = [t for t in pool if identities[t["fileId"]] not in used
                           and t["artist"].casefold() != previous]
            # At most one automatic broad pick per five selected tracks.
            if evidence and (widened+1)*5>i+1:
                options = [t for t in options if t['fileId'] not in broader]
            if not options and name not in RULES:
                options = [t for t in pool if identities[t["fileId"]] not in used]
                alternate = [t for t in options if t['artist'].casefold() != previous]
                options = alternate or options
        if not options:
            break
        if parts:
            # Prefer the least represented genre without bypassing eligibility or pins.
            target_genre = min((g for t in options for g in matched[t["fileId"]]),
                               key=lambda g:(balance[g],parts[0].index(g)))
            options = [t for t in options if target_genre in matched[t["fileId"]]]
            balance[target_genre] += 1
        t = min(options, key=rank)
        previous = t["artist"].casefold()
        artists[previous] += 1
        used.add(identities[t["fileId"]])
        supporters = [u for u in ids if scores[u][t["fileId"]][0]]
        for uid in supporters:
            coverage[uid] += 1
        explanation = scores[ids[0]][t["fileId"]][1] if len(ids)==1 else (
            "Affinité commune" if len(supporters)==len(ids) else "Sélection du groupe")
        row = {k:t.get(k) for k in ("fileId", "recordingId", "title", "artist", "durationMs")}
        fid = t["fileId"]
        widened += int(fid in broader)
        row["reasons"] = [evidence[fid][1] if evidence else broader.get(fid,reason), explanation]
        if i<len(pinned):
            row["reasons"].append("Épinglé")
        if rotating:
            if identities[fid] not in known:
                introduced += 1
                row["reasons"].append("Ajout récent à la bibliothèque" if fid in fresh else "Nouvelle découverte dans la sélection")
            elif fid not in prior_ids:
                row["reasons"].append("Autre version disponible")
            else:
                row["reasons"].append("Conservé dans la sélection")
        result["tracks"].append(row)
    if order is not None:
        selected = {t["fileId"]:t for t in result["tracks"]}
        if not set(pinned)<=set(order) or len(set(order)) != len(order) or not set(order) <= selected.keys():
            raise ValueError("Sélection modifiée ou indisponible")
        result["tracks"] = [selected[f] for f in order]
    rows = result["tracks"]
    if dated and name=="Rap d’anthologie" and any(n>2 for n in Counter(
            t['artist'].casefold() for t in rows).values()):
        warnings.append("Plus de deux titres par artiste pour respecter la période demandée.")
    if rotating:
        current = {row["fileId"] for row in rows}
        result["rotation"] = dict(kept=len(current & prior_ids),added=len(current-prior_ids),
                                  removed=len(prior_ids-current))
        if introduced<goal:
            warnings.append("Pas assez de nouveautés compatibles pour atteindre le renouvellement souhaité.")
        removed = prior_ids-current
        unavailable = removed-by_id.keys()
        if unavailable:
            warnings.append(f"Titres devenus indisponibles ou hors critères : {len(unavailable)}.")
        if removed-unavailable:
            warnings.append(f"Titres remplacés pour varier la sélection : {len(removed-unavailable)}.")
        if len(ids)==1 and any(identities[f] in recent for f in removed-unavailable):
            warnings.append("La rotation a mis de côté des titres écoutés ces sept derniers jours.")
    extended=sum(t['fileId'] in broader for t in rows)
    if evidence and rows:
        warnings.append(f"Genres ciblés ou riffs indiqués · {len(rows)-extended}/{len(rows)}")
        if extended:
            warnings.append(f"Sélection élargie au rock à pulsation régulière · {extended}/{len(rows)}")
    elif extended:
        warnings.append(f"Sélection élargie selon le genre, l’année ou l’énergie · {extended}/{len(rows)}")
    if len(rows) < count:
        help_text={
            METAL_ROCK:'Vérifie les sous-genres métal et hard rock ou indique les riffs dans Mes repères musicaux.',
            'Sport':'Lance l’analyse audio pour mesurer le rythme et l’énergie.',
            'Rap vénère':'Lance l’analyse audio pour mesurer l’énergie du rap.',
            'Route en famille':'Valide les versions dans Mes repères musicaux et lance l’analyse audio.',
            'Rap d’anthologie':'Vérifie les genres rap et hip-hop et les dates de sortie des titres de 12 ans ou plus.',
            'Pop actuelle':'Vérifie les genres et les années originales des titres récents.',
        }.get(name,'Vérifie les genres et les repères musicaux. Deux titres maximum par artiste.')
        if name not in RULES:
            help_text = 'Tous les titres compatibles ont été proposés.'
        warnings.append(f"{len(rows)} titre{'s' if len(rows)!=1 else ''} sur {count}. "+help_text)
    if len(ids)>1:
        counts = [sum(bool(scores[u][r["fileId"]][0]) for r in rows) for u in ids]
        if min(counts)==0 or max(counts)-min(counts)>1:
            warnings.append("Équilibre à revoir avec les participants.")
    return result
