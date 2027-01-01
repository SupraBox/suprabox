"""Private track hearts. No global Jellyfin credential or title-only writes."""
import hashlib
import re
import threading
import time

from flask import abort, jsonify, request
import community
import jelly_config
import library_ui
import listen_history
import personal
import personal_access
import playlist_catalog
import playlist_profiles
import playlist_session
from source_selection import Sources

_locks = [threading.Lock() for _ in range(32)]


def _identity(files,sources,fid):
    group=sources.verified_ids(fid)
    targets=[k for k in group if files[k]['root']=='library']
    target=targets[0] if len(targets)==1 else None
    item=files[target or fid]
    key=item.get('trackid') or target or fid
    return key,target


def _matches(row,track,providers,write):
    """Jellyfin distinguishes a recording from its track on a release."""
    if not row or not row.get('duration'):
        return False
    recording=providers.get('MusicBrainzRecording')
    edition=providers.get('MusicBrainzTrack')
    local=track.get('recordingId')
    slot=track.get('releaseTrackId')
    if recording:
        if local and recording!=local:
            return False
        # A stale edition can still identify a heart for display only.
        if edition and slot and edition!=slot and (write or not local):
            return False
    elif edition:
        # Legacy servers can expose only a single MusicBrainz identifier.
        if (slot or local) and edition not in (slot,local):
            return False
    return playlist_profiles.matches(dict(row,recording=recording,slot=None),track)


def _query(owner,tracks,write):
    """Refresh visible hearts in one request. Search only narrows candidates."""
    actor=owner['actor']
    snapshot=community.get(personal.prefix(actor)+'playlistTracks') or {}
    cached=snapshot.get('files',{}) if snapshot.get('server')==jelly_config.connection()['url'] else {}
    ids=[(cached.get(k) or {}).get('itemId') for k in tracks]
    query=dict(UserId=actor,Recursive='true',IncludeItemTypes='Audio',Fields='Path,ProviderIds',
               EnableImages='false',EnableUserData='true',Limit=200)
    if all(re.fullmatch('[a-fA-F0-9]{32}',key or '') for key in ids):
        query['Ids']=','.join(ids)
    elif len(tracks)==1:
        query['SearchTerm']=next(iter(tracks.values()))['title']
    else:
        query['Filters']='IsFavorite'
    auth=dict(token=owner['token'],device=owner['deviceId'])
    result=playlist_session._call(owner['url'],'/Items',query=query,**auth)
    rows=result['Items']
    if result.get('TotalRecordCount',len(rows))>len(rows) and write:
        return {}
    mapping=playlist_profiles.capture([('Audio',r) for r in rows if r.get('Type')=='Audio' and type((r.get('UserData') or {}).get('IsFavorite')) is bool],owner,time.time())['files']
    providers={r.get("Id"):r.get("ProviderIds") or {} for r in rows}
    matches={}
    for fid,track in tracks.items():
        row=mapping.get(fid)
        if (row and _matches(row,track,providers[row['itemId']],write) and re.fullmatch('[a-fA-F0-9]{32}',row['itemId'])
                and row.get('duration') and sum(r.get('Id')==row['itemId'] for r in rows)==1):
            matches[fid]=row
    return matches


def _account():
    owner=personal_access.owner() if jelly_config.enabled() else None
    if owner and (not owner.get('token') or owner['token']==jelly_config.connection()['key']):
        owner=None
    destination=hashlib.sha256((owner['serverId']+'/'+owner['actor']).encode()).hexdigest() if owner else ''
    return owner,destination


def _saved(user,destination):
    with listen_history.database() as db:
        db.execute('CREATE TABLE IF NOT EXISTS hearts(owner,track,target,liked,pending, PRIMARY KEY(owner,track,target))')
        return {k:(bool(l),bool(p)) for k,l,p in db.execute(
            'SELECT track,liked,pending FROM hearts WHERE owner=? AND target=?',(user,destination))}


def favorites():
    user=personal_access.account()
    body=request.get_json(silent=True)
    if not isinstance(body,dict):
        abort(400)
    ids=body.get('ids')
    change='liked' in body
    if (not isinstance(ids,list) or not 1<=len(ids)<=100 or
        any(not isinstance(k,str) or not re.fullmatch('[a-f0-9]{32}',k) for k in ids)
        or change and (len(ids)!=1 or type(body['liked']) is not bool)):
        abort(400)
    files=library_ui.data['files']
    if change and ids[0] not in files:
        abort(409)
    sources=Sources.for_files(files,ids)
    items={fid:_identity(files,sources,fid) for fid in ids if fid in files}
    owner,destination=_account()
    with _locks[hash(user)%len(_locks)]:
        local=_saved(user,destination)
        initial=local.copy()
        tracks={}
        for _,target in items.values():
            if owner and target:
                track=playlist_catalog._track(files[target],indexed=True)
                if track:
                    tracks[target]=track
        remote={}
        if tracks:
            try:
                remote=_query(owner,tracks,change)
            except playlist_session.ERRORS:
                pass
        result={}
        for fid,(key,target) in items.items():
            row=remote.get(target)
            liked,pending=local.get(key,(False,False))
            if row and (not pending or liked==row['favorite']):
                liked,pending=row['favorite'],False
            if change:
                liked=body['liked']
                pending=bool(owner) and jelly_config.enabled()
                if pending and row and library_ui.data['files'] is files:
                    try:
                        data=playlist_session._call(owner['url'],'/UserFavoriteItems/'+row['itemId'],
                            method='POST' if liked else 'DELETE',device=owner['deviceId'],token=owner['token'])
                        pending=data.get('IsFavorite') is not liked
                    except playlist_session.ERRORS:
                        pass
            if change or row and not pending:
                local[key]=liked,pending
            result[fid]=dict(liked=liked,status='local' if not owner else
                'pending' if pending else 'synced' if row else 'unavailable',group=sources.verified_ids(fid))
        with listen_history.database() as db:
            db.executemany('INSERT OR REPLACE INTO hearts VALUES(?,?,?,?,?)',[
                (user,key,destination,*local[key]) for key,value in local.items() if value!=initial.get(key)])
    return jsonify(favorites=result)


def _remote_list(owner, files):
    # Only the current member's own server and personal token are permitted.
    query=dict(UserId=owner['actor'],Recursive='true',IncludeItemTypes='Audio',
               Fields='Path,ProviderIds',EnableImages='false',EnableUserData='true',
               Filters='IsFavorite',Limit=200,SortBy='SortName',SortOrder='Ascending')
    rows=[]
    seen=set()
    for _ in range(50):
        query['StartIndex']=len(rows)
        page=playlist_session._call(owner['url'],'/Items',query=query.copy(),
                                    token=owner['token'],device=owner['deviceId'])
        items=page['Items']
        for item in items:
            if not re.fullmatch('[a-fA-F0-9]{32}',item['Id']) or item['Id'] in seen:
                raise ValueError('Ambiguous result')
            seen.add(item['Id'])
            rows.append(item)
        if len(rows)>=page.get('TotalRecordCount',len(rows)):
            break
        if not items:
            raise ValueError('Incomplete result')
    else:
        raise ValueError('Too many pages')
    rows=[r for r in rows if r.get('Type')=='Audio' and (r.get('UserData') or {}).get('IsFavorite') is True]
    mapped=playlist_profiles.capture([('Audio',r) for r in rows],owner,time.time())['files']
    providers={r['Id']:r.get('ProviderIds') or {} for r in rows}
    ids=set()
    conflicts=[]
    for fid,row in mapped.items():
        f=files.get(fid)
        if not f or not row:
            continue
        track=playlist_catalog._track(f,indexed=True)
        if track and _matches(row,track,providers[row['itemId']],False):
            ids.add(fid)
        else:
            conflicts.append(dict(title=f['title'],artist=f.get('trackArtist') or f['artist']))
    return ids,conflicts,len(rows)-len(ids)


def collection():
    user=personal_access.account()
    owner,destination=_account()
    files=library_ui.data['files']
    saved=_saved(user,destination)
    status='local'
    ids,conflicts,excluded=set(),[],0
    if owner:
        try:
            ids,conflicts,excluded=_remote_list(owner,files)
            status='jellyfin'
        except playlist_session.ERRORS:
            status='offline'
    # Never reintroduce a remote unlike through a stale cached like.
    wanted={k for k,(liked,pending) in saved.items() if liked and (pending or status!='jellyfin')}
    if wanted:
        ids.update(fid for fid,f in files.items() if (f.get('trackid') or fid) in wanted)
    sources=Sources.for_files(files,ids)
    anchors={}
    for fid in sorted(ids):
        key,target=_identity(files,sources,fid)
        if saved.get(key)==(False,True):
            continue
        anchors.setdefault(sources.verified_ids(fid),target or fid)
    choices=sources.album_choices(anchors.values())
    tracks=[]
    for fid in anchors.values():
        decision=choices.get(fid)
        if not decision or not decision['selectedFileId']:
            excluded+=1
            continue
        f=files[fid]
        audio=[]
        for source in decision['sources']:
            if not source['reason']:
                copy=files[source['fileId']]
                audio.append(dict({k:copy.get(k) for k in ('id','codec','root','seconds','kbps')},
                                  automatic=copy['id']==decision['selectedFileId']))
        tracks.append(dict(title=f['title'],artist=f.get('trackArtist') or f['artist'],
                           album=f.get('album',''),cover=fid,files=audio))
    if files is not library_ui.data['files']:
        abort(409)
    tracks.sort(key=lambda t:(t['artist'].casefold(),t['title'].casefold()))
    return jsonify(tracks=tracks,status=status,conflicts=conflicts,excluded=excluded)
