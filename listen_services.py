"""Transport adapters. Credentials never enter the listening log or client."""
from datetime import datetime, timezone
import re
import threading
import requests
import time
import community
import jelly_config
import personal
import personal_access
import playlist_profiles
import playlist_session


def connection(service,user):
    if service=='jellyfin' and jelly_config.enabled():
        owner = personal_access.owner()
        if owner and owner.get('token') and owner['token']!=jelly_config.connection()['key']:
            return owner['serverId']+'/'+owner['actor'], lambda track,ts: jellyfin(owner,track,ts)


def jellyfin_file(fid, snapshot):
    """Report one verified occurrence only. Do not infer identity from a title."""
    import library_ui
    from source_selection import Sources
    files = library_ui.data['files']
    origin = files.get(fid, {})
    if origin.get('root')!='archive':
        return fid
    if not origin.get('release') or origin.get('codec')!='FLAC':
        return None
    decision = Sources.for_files(files,[fid]).select(fid)
    if decision['issue'] or any(s['reason'] for s in decision['sources']):
        return None
    targets = [s['fileId'] for s in decision['sources'] if files[s['fileId']]['root']=='library']
    if len(targets)!=1 or not snapshot['files'].get(targets[0]):
        return None
    return targets[0]


_locks=[threading.Lock() for _ in range(32)]
_retry={}


def snapshot_for(owner):
    """Refresh only this account's private index. Coalesce concurrent cold starts."""
    cfg=jelly_config.connection()
    actor=owner['actor']
    if owner['url']!=cfg['url'] or not owner.get('token') or owner['token']==cfg.get('key'):
        return None
    key=personal.prefix(actor)+'playlistTracks'
    with _locks[hash(key)%len(_locks)]:
        cached=community.get(key) or {}
        if (cached.get('schema')==2 and cached.get('server')==cfg['url']
                and 0<=time.time()-cached.get('updated',0)<86400):
            return cached
        if _retry.get(key,0)>time.monotonic():
            return None
        _retry[key]=time.monotonic()+60
        try:
            rows=list(personal.fetch_for_owner(actor,owner,cfg))
            profile=personal.summarize(rows)
            fresh=playlist_profiles.capture(rows,cfg,profile['updated'])
            if jelly_config.connection()['url']!=cfg['url'] or not jelly_config.enabled():
                return None
            community.store_many({key:fresh,personal.prefix(actor)+'listening':profile})
            _retry.pop(key,None)
            return fresh
        except (*playlist_session.ERRORS,requests.RequestException):
            return None


def resolve(owner,track):
    if not jelly_config.enabled():
        return None,'unavailable'
    actor=owner['actor']
    snapshot=snapshot_for(owner)
    if not snapshot:
        return None,'pending'
    fid = jellyfin_file(track['fileId'],snapshot)
    if not fid:
        return None,'unavailable'
    row = snapshot['files'].get(fid)
    if not row or not re.fullmatch('[a-fA-F0-9]{32}',row.get('itemId','')):
        return None,'unavailable'
    item = row['itemId']
    auth = dict(device=owner['deviceId'],token=owner['token'])
    try:
        # Revalidate visibility and path with the verified personal session.
        data = playlist_session._call(owner['url'],'/Items',query=dict(
            UserId=actor,Ids=item,Fields='Path,ProviderIds',IncludeItemTypes='Audio'),**auth)
        rows = data['Items']
        if len(rows)!=1 or rows[0]['Id']!=item:
            return None,'unavailable'
        fresh = playlist_profiles.capture([('Audio',rows[0])],owner,int(time.time()))['files'].get(fid)
        if not fresh:
            return None,'unavailable'
        if not playlist_profiles.matches(fresh,track):
            return None,'conflict'
    except (*playlist_session.ERRORS,requests.RequestException):
        return None,'pending'
    return item,None


def report(owner,item,event,phase,position,paused):
    endpoint={'start':'','progress':'/Progress','stop':'/Stopped'}[phase]
    body=dict(ItemId=item,PlaySessionId=event,PositionTicks=position*10000,
              IsPaused=paused,CanSeek=True,PlayMethod='DirectPlay')
    playlist_session._call(owner['url'],'/Sessions/Playing'+endpoint,method='POST',
                           device=owner['deviceId'],token=owner['token'],body=body)


def jellyfin(owner,track,ts):
    item,status=resolve(owner,track)
    if status:
        return status
    auth=dict(device=owner['deviceId'],token=owner['token'])
    date = datetime.fromtimestamp(ts,timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    playlist_session._call(owner['url'],'/UserPlayedItems/'+item,method='POST',query=dict(datePlayed=date),**auth)
    return 'sent'
