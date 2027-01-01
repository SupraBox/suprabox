"""Offline selection on normalized, permission-checked snapshots. No external I/O."""
from collections import Counter
import re

# Accepted genres, required trait (one of), energy targets by third, explanation.
RULES = {
    "Rap d’anthologie": ({"rap", "hip-hop"}, {"classic"}, (55, 75, 60), "Rap reconnu comme classique"),
    "Rap vénère": ({"rap", "hip-hop"}, {"aggressive"}, (78, 93, 85), "Rap agressif à forte énergie"),
    "Hip-hop moderne": ({"hip-hop", "rap"}, {"trap", "drill", "modern"}, (58, 80, 65), "Production hip-hop contemporaine"),
    "Métal et Rock": ({"metal", "rock"}, {"riff", "heavy"}, (65, 90, 72), "Guitares et riffs marqués"),
    "Rock alternatif": ({"alternative rock", "indie rock", "rock"}, {"alternative", "indie", "grunge"}, (52, 75, 48), "Esthétique rock alternative"),
    "Sport": (set(), {"steady"}, (72, 90, 75), "Pulsation régulière et énergie soutenue"),
    "Route en famille": (set(), set(), (55, 68, 45), "Version validée pour le trajet familial"),
    "Électro / French Touch": ({"electro", "house", "french touch"}, {"groove", "filtered", "disco"}, (60, 82, 70), "Groove électronique"),
    "Chanson à texte": ({"chanson", "folk", "pop"}, {"story", "poetry"}, (40, 60, 35), "Texte narratif ou poétique"),
    "Pop actuelle": ({"pop"}, set(), (58, 77, 62), "Pop de sortie récente"),
}


def eligible(name, track, year):
    genres, traits, _, _ = RULES[name]
    tags = set(track.get("traits", []))
    if genres and not genres.intersection(track.get("genres", [])):
        return False
    if traits and not traits.intersection(tags):
        return False
    if tags & {"skit", "spoken intro"}:
        return False
    age = year - (track.get("originalYear") or 0)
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


def preview(name, profiles, tracks, *, year, count=20, excluded=(), order=None):
    """Return a fresh draft. An explicit order can trim or rearrange this selection."""
    if name not in RULES or not profiles or not 1 <= count <= 100:
        raise ValueError("Intention, profils ou longueur invalides")
    ids = sorted(profiles)
    if len(ids) > 1 and any(set(p.get("consent", ())) != set(ids) for p in profiles.values()):
        raise ValueError("Accord de chaque profil requis pour ce groupe")
    warnings = []
    result = dict(name=name, profileIds=ids, tracks=[], warnings=warnings)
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
    pool = [t for f,t in library.items() if identities[f] not in used and eligible(name, t, year)]
    scores = {}
    for uid, p in profiles.items():
        seeds = [library[f] for f in p.get("examples", ()) if f in library and identities[f] not in used]
        scores[uid] = {t["fileId"]: preference(t, p, seeds) for t in pool}
    if any(not any(v for v, _ in table.values()) for table in scores.values()):
        warnings.append("Affinités insuffisantes pour au moins un profil. Ajouter des titres exemples.")
    targets, reason = RULES[name][2:]
    coverage, artists = Counter(), Counter()
    previous = None
    for i in range(count):
        target = targets[min(2, 3*i//count)]
        floor = min(coverage[u] for u in ids)

        def rank(t):
            values = [scores[u][t["fileId"]][0] for u in ids]
            benefit = sum(v/(1+coverage[u]) for u, v in zip(ids, values))
            energy = t.get("energy")
            distance = abs(energy-target) if energy is not None else 50
            underserved = sum(v > 0 and coverage[u] == floor for u,v in zip(ids,values))
            return (-underserved, -benefit, artists[t["artist"].casefold()], distance, t["fileId"])

        options = [t for t in pool if identities[t["fileId"]] not in used and t["artist"].casefold() != previous
                   and artists[t["artist"].casefold()] < 2]
        if not options:
            break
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
        row["reasons"] = [reason, explanation]
        result["tracks"].append(row)
    if order is not None:
        selected = {t["fileId"]:t for t in result["tracks"]}
        if len(set(order)) != len(order) or not set(order) <= selected.keys():
            raise ValueError("Sélection modifiée ou indisponible")
        result["tracks"] = [selected[f] for f in order]
    rows = result["tracks"]
    if len(rows) < count:
        warnings.append(f"{len(rows)} titres sur {count}. Réduire la durée ou enrichir les métadonnées.")
    if len(ids)>1:
        counts = [sum(bool(scores[u][r["fileId"]][0]) for r in rows) for u in ids]
        if min(counts)==0 or max(counts)-min(counts)>1:
            warnings.append("Équilibre à revoir avec les participants.")
    return result
