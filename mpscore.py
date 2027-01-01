"""Record the distances Beets computed before applying the selected release."""
import json
import os
from pathlib import Path
from beets.plugins import BeetsPlugin


class SupraBoxScorePlugin(BeetsPlugin):
    def __init__(self):
        super().__init__()
        import acoustid
        acoustid.set_base_url('https://api.acoustid.org/v2/')
        self.register_listener("import_task_apply", self.capture)

    def capture(self, task, **kwargs):
        match = task.match
        target = self.config["report"].get(str)
        if not target or not getattr(match, "mapping", None):
            return
        d = match.distance
        scores = {os.path.basename(os.fsdecode(item.path)): float(d.tracks[track])
                  for item, track in match.mapping.items() if track in d.tracks}
        from sys import modules
        plugin=modules.get('beetsplug.chroma')
        matches=getattr(plugin,'_matches',{})
        acoustic={os.path.basename(os.fsdecode(item.path)): track.track_id in matches[item.path][0]
                  for item,track in match.mapping.items() if matches and item.path in matches}
        durations={os.path.basename(os.fsdecode(item.path)): round(abs(item.length-track.length),2)
                   for item,track in match.mapping.items() if getattr(item,'length',None) and track.length}
        info=match.info
        date=[]
        for component,width in [(info.original_year,4),(info.original_month,2),(info.original_day,2)]:
            if not component:
                break
            date.append(str(component).zfill(width))
        album=dict(GENRE=info.genres, ORIGINALDATE='-'.join(date), ORIGINALYEAR=info.original_year,
                   BARCODE=info.barcode, LABEL=info.label, CATALOGNUMBER=info.catalognum,
                   MEDIA=info.media, RELEASECOUNTRY=info.country, LANGUAGE=info.language,
                   SCRIPT=info.script, MUSICBRAINZ_ALBUMCOMMENT=info.albumdisambig,
                   RELEASESTATUS=info.albumstatus, RELEASETYPE=info.albumtypes)
        tracks={str(t.index):dict(ISRC=getattr(t,"isrc",None), COMPOSER=t.composers, COMPOSERSORT=t.composer_sort,
                    ARRANGER=t.arrangers, LYRICIST=t.lyricists, REMIXER=t.remixers,
                    WORK=t.work, MUSICBRAINZ_WORKID=t.mb_workid, DISCSUBTITLE=t.disctitle,
                    MUSICBRAINZ_TRACKCOMMENT=getattr(t,"trackdisambig",None),
                    MUSICBRAINZ_RELEASETRACKID=t.release_track_id) for t in match.mapping.values()}
        Path(target).write_text(json.dumps(dict(release=info.album_id, edition=info.albumdisambig or "",
                                              durations=durations,chroma=bool(plugin),acoustic=acoustic,albumTags=album,trackTags=tracks,
                                              distance=float(d),tracks=scores)))
