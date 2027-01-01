"""Shared UPnP transport. Python standard library only."""
import http.client
import ipaddress
import re
import socket
import time
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

NETWORKS = tuple(map(ipaddress.ip_network, ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16')))
RENDERER = 'urn:schemas-upnp-org:device:MediaRenderer:1'


class Error(Exception):
    pass


class UnsupportedNext(Error):
    pass


class UnsupportedSeek(Error):
    pass


class PlayRefused(Error):
    def __init__(self):
        super().__init__('Lecture refusée par le récepteur (UPnP 701).')


class FormatError(Error):
    pass


def lan(url, expected=None):
    if not isinstance(url,str) or len(url)>1024 or any(ord(c)<33 or ord(c)>126 for c in url):
        raise Error('URL HTTP locale invalide.')
    try:
        u = urlsplit(url)
        ip = ipaddress.IPv4Address(u.hostname)
        valid = (u.scheme=='http' and u.username is None and not u.fragment and
                 u.port!=0 and any(ip in net for net in NETWORKS) and
                 (not expected or expected==str(ip)))
    except ValueError:
        valid = False
    if not valid:
        raise Error('Adresse HTTP IPv4 privée requise sur le même appareil.')
    return u


def xml(url, body=None, headers=None):
    u = lan(url)
    connection = http.client.HTTPConnection(u.hostname,u.port or 80,timeout=2)
    try:
        target = (u.path or '/') + ('?'+u.query if u.query else '')
        connection.request('POST' if body else 'GET',target,body,headers or {})
        response = connection.getresponse()
        data = response.read(262145)
        if (response.status not in (200,500) or len(data)>262144 or
                b'<!DOCTYPE' in data.upper() or b'\x00' in data):
            raise Error('Réponse UPnP refusée.')
        root = ET.fromstring(data.decode('utf-8-sig'))
        for e in root.iter():
            e.tag = e.tag.split('}')[-1]
        return root
    finally:
        connection.close()


def describe(url, expected=None, *, fetch=xml):
    ip = lan(url,expected).hostname
    root = fetch(url)
    for dev in root.iter('device'):
        if not re.fullmatch(r'urn:schemas-upnp-org:device:MediaRenderer:\d+',dev.findtext('deviceType','')):
            continue
        for service in dev.findall('serviceList/service'):
            kind = service.findtext('serviceType','')
            path = service.findtext('controlURL')
            if path and re.fullmatch(r'urn:schemas-upnp-org:service:AVTransport:\d+',kind):
                control = urljoin(root.findtext('URLBase') or url,path)
                lan(control,ip)
                name = (dev.findtext('friendlyName') or ip)[:100]
                device = dict(ip=ip,control=control,kind=kind,name=name)
                if dev.findtext('UDN'):
                    device['udn']=dev.findtext('UDN')[:256]
                for svc in dev.findall('serviceList/service'):
                    service_type = svc.findtext('serviceType','')
                    endpoint = svc.findtext('controlURL')
                    if endpoint and re.fullmatch(r'urn:schemas-upnp-org:service:(?:ConnectionManager|RenderingControl):\d+',service_type):
                        try:
                            addr = urljoin(root.findtext('URLBase') or url,endpoint)
                            lan(addr,ip)
                        except (Error,ValueError):
                            continue
                        device['rendering' if ':RenderingControl:' in service_type else 'manager'] = dict(control=addr,kind=service_type)
                if (dev.findtext('manufacturer','').strip().casefold()=='harman kardon'
                        and re.fullmatch(r'AVR171(?:0|, AVR1710)?',dev.findtext('modelName','').strip(),re.I)):
                    device['relativeHK']=True
                return device
    raise Error('Aucun service AVTransport sur ce récepteur.')


def search(*, resolve=describe, check=lambda: None, allowed=None, interface=None):
    check()
    query = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\n'
             'MAN: "ssdp:discover"\r\nMX: 1\r\nST: '+RENDERER+'\r\n\r\n')
    found = {}
    replies = 0
    with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.IPPROTO_IP,socket.IP_MULTICAST_TTL,1)
        if interface:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(interface))
        for target in (RENDERER,'urn:schemas-upnp-org:service:AVTransport:1'):
            check()
            sock.sendto(query.replace(RENDERER,target).encode(),('239.255.255.250',1900))
        end = time.monotonic()+2
        while len(found)<12 and time.monotonic()<end:
            sock.settimeout(max(.01,end-time.monotonic()))
            try:
                packet,(ip,_) = sock.recvfrom(8192)
            except socket.timeout:
                break
            if allowed is not None and ip not in allowed:
                continue
            replies += 1
            match = re.search(rb'(?im)^location:[ \t]*(\S+)',packet)
            if match:
                url = match[1].decode('latin1')
                try:
                    lan(url,ip)
                except Error:
                    continue
                found[ip,url] = None
    result = {}
    for ip,url in found:
        check()
        if time.monotonic()>end+6:
            break
        try:
            device = resolve(url,ip)
            result[device['control']] = device
        except (Error,OSError,ValueError,ET.ParseError,http.client.HTTPException):
            continue
    if not result:
        if not replies:
            raise Error('Aucune réponse DLNA. Vérifie que le récepteur est allumé et que le réseau de SupraBox laisse passer la découverte SSDP (UDP 1900).')
        if not found:
            raise Error('Réponse DLNA reçue sans adresse HTTP locale valide. Vérifie l’adresse annoncée par le pont.')
        raise Error('Des appareils répondent, mais aucune sortie audio compatible n’est accessible. Vérifie le service AVTransport et l’accès à la description UPnP.')
    return list(result.values())


def soap(device, action, *, fetch=xml, **args):
    kind = device['kind']
    inputs = args if action=='GetProtocolInfo' else dict(InstanceID=0,**args)
    params = ''.join(f'<{k}>{escape(str(v))}</{k}>' for k,v in inputs.items())
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
            f'<s:Body><u:{action} xmlns:u="{kind}">{params}</u:{action}></s:Body></s:Envelope>')
    root = fetch(device['control'],body.encode(),{'Content-Type':'text/xml; charset="utf-8"',
                                                'SOAPAction':f'"{kind}#{action}"'})
    code = root.findtext('.//errorCode')
    if action=='SetNextAVTransportURI' and code in ('401','602'):
        raise UnsupportedNext('Préchargement indisponible.')
    if action=='Seek' and code in ('401','501','602','701','710','711'):
        raise UnsupportedSeek('Déplacement refusé.')
    if action=='Play' and code=='701':
        raise PlayRefused()
    if action=='Stop' and code=='701':
        # The renderer may already be stopped at the end of a queue entry.
        return {}
    if code in ('704','714'):
        raise FormatError('Format refusé par le récepteur.')
    if code in ('716','737'):
        raise Error('Format ou URL refusé. Essaie une autre source et vérifie l’accès LAN.')
    result = root.find('Body/'+action+'Response')
    if result is None:
        raise Error(f'{action} indisponible ou refusé par le récepteur.')
    return {e.tag:e.text or '' for e in result}


def timestamp(t):
    return f'{t//3600:02}:{t//60%60:02}:{t%60:02}'


def art_uri(uri):
    # Both servers validate the underlying stream ticket, including its suffix.
    return uri+'.jpg'


def metadata(uri,mime,title,duration,size,converted):
    ms=round(duration*1000)
    length=timestamp(ms//1000)+f'.{ms%1000:03}'
    flags='DLNA.ORG_OP=01;DLNA.ORG_CI='+str(int(converted))
    return ('<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
            'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
            '<item id="1" parentID="0" restricted="1"><dc:title>'+escape(title)+'</dc:title>'
            '<upnp:class>object.item.audioItem.musicTrack</upnp:class>'
            f'<upnp:albumArtURI>{escape(art_uri(uri))}</upnp:albumArtURI>'
            f'<res size="{size}" duration="{length}" protocolInfo="http-get:*:{mime}:{flags}">{escape(uri)}</res></item></DIDL-Lite>')

def hk_step(device,step):
    """Send exactly one main-zone remote key. Never retry a relative command."""
    if not device.get('relativeHK') or step not in ('1','-1'):
        raise Error('Commande DLNA indisponible.')
    host=lan(device['control'],device['ip']).hostname
    key='volume-up' if step=='1' else 'volume-down'
    body=('<?xml version="1.0" encoding="UTF-8"?><harman><avr><common><control>'
          f'<name>{key}</name><zone>Main Zone</zone><para></para>'
          '</control></common></avr></harman>').encode('ascii')
    header=('POST AVR HTTP/1.1\r\nHost: :10025\r\nUser-Agent: SupraBox\r\n'
            f'Content-Length: {len(body)}\r\n\r\n').encode('ascii')
    with socket.create_connection((host,10025),timeout=2) as conn:
        conn.sendall(header+body)
    return {}
