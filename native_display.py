"""Read-only SDL2 screen. No audio device, browser, credentials or LAN listener."""
import argparse
import bisect
import ctypes
from functools import lru_cache
import http.client
import io
import math
import json
import os
from pathlib import Path
import sys
import threading
import time

os.environ.setdefault('PYGAME_HIDE_SUPPORT_PROMPT', '1')
import pygame as pg

MODES = ('immersif', 'audiophile', 'paroles')
SIZE = (1280, 720)
WHITE, SOFT, LIME, DARK = (250, 251, 247), (181, 202, 195), (198, 248, 133), (9, 19, 23)


ACCENTS = {'green': LIME, 'orange': (255,152,46), 'red': (255,96,108),
           'blue': (64,202,255), 'violet': (191,138,255)}


def fetch(path):
    conn = http.client.HTTPConnection('127.0.0.1', 8792, timeout=7)
    try:
        conn.request('GET', path)
        response = conn.getresponse()
        mime = 'image/jpeg' if path == '/cover' else 'application/json'
        if response.status != 200 or response.headers.get_content_type() != mime:
            raise ValueError('Display unavailable')
        data = response.read(4194305)
        if len(data) > 4194304:
            raise ValueError('Response too large')
        return data
    finally:
        conn.close()


def text(value):
    return ''.join(c for c in value[:240] if c.isprintable()).strip() if isinstance(value, str) else ''


def number(value):
    return value if type(value) is int and 0 <= value <= 86400000 else 0


def parse(raw):
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        return None
    power = obj.get('tvPower')
    if not (isinstance(power,dict) and type(power.get('idle')) is int
            and type(power.get('eco')) is int and 1 <= power['idle'] < power['eco'] <= 1440
            and type(power.get('cec')) is bool):
        power = dict(idle=2,eco=10,cec=False)
    remote = None
    revision = obj.get('tvRevision')
    if obj.get('tvView') in MODES and isinstance(revision, str) and 0 < len(revision) <= 256:
        remote = (revision, MODES.index(obj['tvView']))
    if obj.get('active') is not True:
        return {'remote':remote,'power':power} if remote else None
    track = obj.get('track')
    if not isinstance(track, dict):
        return None
    lines = obj.get('lyrics') or []
    wave = obj.get('waveform') or []
    quality = obj.get('quality') or {}
    following = obj.get('next') or {}
    if not isinstance(lines, list) or not isinstance(wave, list):
        return None
    lines = sorted((number(l['ms']), text(l.get('text'))) for l in lines[:5000]
                   if isinstance(l, dict) and type(l.get('ms')) is int and text(l.get('text')))
    accent = obj.get('tvAccent')
    return dict(remote=remote, power=power, hdmi=obj.get('output')=='HDMI', accent=ACCENTS.get(accent,LIME) if isinstance(accent,str) else LIME,
                title=text(track.get('title')), artist=text(track.get('artist')),
                album=text(track.get('album')), playing=obj.get('playing') is True,
                duration=number(obj.get('durationMs')), position=number(obj.get('positionMs')),
                next=text(following.get('title')) if isinstance(following, dict) else '',
                quality=quality if isinstance(quality, dict) else {},
                times=[ms for ms, _ in lines], lyrics=[line for _, line in lines],
                wave=[min(number(v),255) for v in wave[:4096]])


class Energy:
    def __init__(self):
        self.since = None
        self.idle, self.eco = 120, 600

    def update(self, item, now):
        if self.since is None:
            self.since = now
        if item:
            power = item['power']
            self.idle, self.eco = power['idle']*60, power['eco']*60
            playing = bool(item.get('playing'))
            if playing:
                self.since = now
        elapsed = now-self.since
        return 'eco' if elapsed>=self.eco else 'black' if elapsed>=self.idle else 'awake'


def poll(stop, inbox, energy_mode=None):
    """Use one latest frame. Never block the SDL thread on Core or cover requests."""
    energy = Energy()
    key = image = previous = gap = None
    retry = 0
    while not stop.is_set():
        try:
            item = parse(fetch('/state'))
            now = time.monotonic()
            current = ((item['album'], item['artist'], item['title'])
                       if item and 'title' in item else None)
            # A transport handoff can report idle between two valid snapshots.
            # Only bridge a short gap on the same display. Errors clear immediately.
            if (not current and item and previous and previous.get('playing')
                    and item.get('remote') and item['remote']==previous.get('remote')):
                if gap is None:
                    gap = now
                if now-gap < 2:
                    stop.wait(.4)
                    continue
            gap = None
            previous = item
            if key != current:
                key, image, retry = current, None, 2
            if current is not None and image is None and retry:
                retry -= 1
                try:
                    image = fetch('/cover')
                except (OSError, ValueError, http.client.HTTPException):
                    pass
            inbox[0] = (item, image, now)
        except (OSError, ValueError, RecursionError, http.client.HTTPException):
            item = key = image = previous = gap = None
            inbox[0] = (None, None, time.monotonic())
        mode = energy.update(item,time.monotonic())
        if energy_mode is not None:
            energy_mode[0] = mode
        near_end = (item and item.get('playing') and item.get('duration')
                    and 0 <= item['duration']-item['position'] <= 3500)
        stop.wait(6 if mode=='eco' else .6 if near_end else 1.5 if item and item.get('playing') else 3)


def decode(data):
    """Accept only bounded JPEGs generated by the thumbnail endpoint."""
    if not data or not data.startswith(b'\xff\xd8'):
        return None
    i = 2
    while i + 9 <= len(data) and data[i] == 255:
        size = int.from_bytes(data[i+2:i+4], 'big')
        if size < 2:
            break
        if data[i+1] in (192, 194):
            w, h = (int.from_bytes(data[j:j+2], 'big') for j in (i+5,i+7))
            if 0 < w <= 2048 and 0 < h <= 2048:
                try:
                    return pg.image.load(io.BytesIO(data), 'cover.jpg')
                except (pg.error, ValueError):
                    pass
            break
        i += 2 + size


@lru_cache(maxsize=24)
def font(size, bold):
    name = 'DejaVuSans' + ('-Bold' if bold else '') + '.ttf'
    file = Path('/usr/share/fonts/truetype/dejavu') / name
    return pg.font.Font(str(file), size) if file.is_file() else pg.font.SysFont('Arial', size, bold)


def clock(ms):
    minutes, seconds = divmod(ms // 1000, 60)
    return f'{minutes}:{seconds:02}'


def position(item, elapsed):
    value = item['position'] + (round(elapsed * 1000) if item['playing'] else 0)
    return min(value, item['duration']) if item['duration'] else value


def quality(q):
    bits, rate, channels, kbps = (number(q.get(k)) for k in ('bits', 'rate', 'channels', 'kbps'))
    return [('FORMAT', text(q.get('codec'))), ('RÉSOLUTION', f'{bits} bits' if bits else ''),
            ('FRÉQUENCE', f'{rate/1000:g} kHz'.replace('.', ',') if rate else ''),
            ('CANAUX', 'Stéréo' if channels == 2 else str(channels) if channels else ''),
            ('DÉBIT', f'{kbps} kb/s' if kbps else '')]


class View:
    def __init__(self, screen, mode):
        self.screen, self.mode = screen, mode
        self.revision = None
        self.small = self.outgoing = None
        self.change_at = self.spin_time = 0.
        self.spin_stamp = None
        self.accent = LIME
        self.last = self.image = self.art = self.paused = self.key = None
        self.background = pg.Surface(SIZE)
        self.background.fill(DARK)

    def label(self, msg, x, y, width, size, color=WHITE, bold=False, minimum=None):
        if not msg:
            return
        face = font(size, bold)
        if minimum and face.size(msg)[0] > width:
            face = font(max(minimum, int(size * width / face.size(msg)[0])), bold)
        if face.size(msg)[0] > width:
            lo, hi = 0, len(msg)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if face.size(msg[:mid]+'…')[0] <= width:
                    lo = mid
                else:
                    hi = mid - 1
            msg = msg[:lo] + '…'
        self.screen.blit(face.render(msg, True, color), (x, y))

    def active_lyric(self, msg, x, width):
        # Keep the active line in the space between neighbouring lyrics.
        if font(30, True).size(msg)[0] > width:
            words = msg.split()
            if len(words)>1:
                cut = min(range(1,len(words)), key=lambda i:abs(len(' '.join(words[:i]))-len(msg)/2))
                for i,part in enumerate((words[:cut],words[cut:])):
                    self.label(' '.join(part),x,349+i*36,width,29,self.accent,True,21)
                return
        self.label(msg,x,363,width,36,self.accent,True,21)

    def brand(self, x, y, dim=False):
        pg.draw.rect(self.screen, (50, 72, 64) if dim else self.accent, (x, y, 34, 34), border_radius=10)
        for i, h in enumerate((5, 14, 22, 10, 5)):
            pg.draw.rect(self.screen, DARK, (x+6+i*5, y+17-h//2, 3, h), border_radius=1)
        self.label('SupraBox', x+46, y+2, 210, 24, (72, 94, 86) if dim else WHITE, True)

    def artwork(self, image):
        if self.image is image:
            return
        self.small = self.outgoing = None
        self.image, self.art = image, decode(image)
        if self.art:
            # JPEGs are often RGB24. A 24-bit smoothscale into a 32-bit
            # destination writes only three quarters of each scanline.
            blur = pg.transform.smoothscale(self.art, (5, 4)).convert(self.background)
            blur.fill((35, 38, 40), special_flags=pg.BLEND_RGB_MULT)
            blur.fill(DARK, special_flags=pg.BLEND_RGB_ADD)
            pg.transform.smoothscale(blur, SIZE, self.background)
            self.art = pg.transform.smoothscale(self.art, (424, 424))
            self.small = pg.transform.smoothscale(self.art,(337,337)).convert(self.background)
        else:
            self.background.fill(DARK)

    def record(self, extension):
        x=240+round(134*extension)
        center=(x,355)
        pg.draw.circle(self.screen,(12,15,18),center,164)
        for radius in range(63,161,5):
            pg.draw.circle(self.screen,(38,43,47),center,radius,1)
        angle=-self.spin_time*math.pi/2  # Pygame arcs increase counterclockwise.
        for phase in (angle,angle+math.pi):
            for radius in range(65,160,5):
                pg.draw.arc(self.screen,(76,82,87),(x-radius,355-radius,2*radius,2*radius),
                            phase,phase+.34,2)
        pg.draw.circle(self.screen,self.accent,center,59)
        pg.draw.circle(self.screen,(16,19,21),center,8)

    def jacket(self, art, tilt=0., lift=0.):
        # Approximate perspective with strips only during the exchange.
        left=72+round(abs(tilt)*25)
        bottom=524-round(lift*144)
        w=337-round(abs(tilt)*50)
        h=337-round(abs(tilt)*331)
        shadow=pg.Surface((w,h))
        shadow.fill((0,0,0))
        shadow.set_alpha(100)
        self.screen.blit(shadow,(left+6,bottom-h+8+round(lift*10)))
        if not tilt:
            self.screen.blit(art,(left,bottom-h))
            return
        for y in range(0,h,8):
            end=min(y+8,h)
            inset=round((1-y/h)*abs(tilt)*30)
            source=art.subsurface(0,y*337//h,337,end*337//h-y*337//h)
            strip=pg.transform.scale(source,(w-2*inset,end-y))
            self.screen.blit(strip,(left+inset,bottom-h+y))

    def jukebox(self, elapsed):
        if not self.outgoing:
            self.record(1)
            self.jacket(self.small)
            return
        def ease(t):
            t=max(0.,min(1.,t))
            return t*t*(3-2*t)
        if elapsed<.4:
            self.record(1-ease(elapsed/.4))
            self.jacket(self.outgoing)
        elif elapsed<1.05:
            # Fold the old cover to its edge, then unfold the new one.
            t=(elapsed-.4)/.65
            tilt=ease(2*min(t,1-t))
            self.jacket(self.outgoing if t<.5 else self.small,tilt,tilt)
        else:
            self.record(ease((elapsed-1.05)/.45))
            self.jacket(self.small)

    def frame(self, snapshot, now):
        data, image, stamp = snapshot
        if now-stamp > 12:
            data = image = None
        if data and data.get('remote'):
            revision, mode = data['remote']
            if revision != self.revision:
                self.mode, self.revision = mode, revision
                self.paused = now
            if 'title' not in data:
                data = image = None
        if data:
            self.accent = data.get('accent', LIME)
        old=self.small
        self.artwork(image)
        if (old and self.small and self.key and data
                and self.key[2] and data['album'] and self.key[2]!=data['album']):
            self.outgoing,self.change_at=old,now
        elapsed=now-self.change_at
        if self.outgoing and elapsed>=1.5:
            self.outgoing=None
        if data and data['playing'] and self.small:
            speed=max(0.,1-elapsed/.4,(elapsed-1.05)/.45) if self.outgoing else 1.
            if self.spin_stamp is not None:
                self.spin_time=(self.spin_time+(now-self.spin_stamp)*speed)%4
            self.spin_stamp=now
        else:
            self.spin_stamp=None
        key = (data['title'], data['artist'], data['album']) if data else None
        if not data or data['playing'] or self.key != key or self.paused is None:
            self.paused = now
        self.key = key
        if not data or now-self.paused >= 60:
            phase = int(now//30)
            if self.last == ('idle',phase):
                return False
            self.last = ('idle',phase)
            self.screen.fill((3, 5, 6))
            self.brand(100+phase*313%905, 90+phase*139%500, True)
            return True

        ms = position(data, max(0, now-stamp))
        line = bisect.bisect_right(data['times'], ms)-1
        spin=int(elapsed*15) if self.outgoing else int(self.spin_time*4)
        state = (spin, bool(self.outgoing), key, self.mode, self.accent, data['playing'], ms//1000, line, id(self.art),
                 data['quality'], data['duration'], data['next'], data['lyrics'], data['wave'])
        if self.last == state:
            return False
        self.last = state
        self.screen.blit(self.background, (0,0))
        self.brand(72, 49)
        self.label(MODES[self.mode].capitalize(), 999, 55, 152, 19, SOFT)
        for i in range(3):
            pg.draw.circle(self.screen, self.accent if self.mode == i else SOFT, (1160+i*19,67), 5 if self.mode == i else 3)
        if self.small:
            self.jukebox(elapsed)
        else:
            pg.draw.rect(self.screen, (25, 45, 47), (72,143,424,424), border_radius=16)
            for i, h in enumerate((38, 102, 160, 76, 36)):
                pg.draw.rect(self.screen, self.accent, (202+36*i,355-h//2,19,h), border_radius=9)
        x, width = 568, 640
        self.label('EN LECTURE' if data['playing'] else 'EN PAUSE', x, 146, width, 16, self.accent, True)
        if self.mode == 2:
            self.label(data['title'], x, 186, width, 32, bold=True, minimum=24)
            self.label(data['artist'], x, 233, width, 23, SOFT)
            if not data['lyrics']:
                self.label('Paroles synchronisées indisponibles', x, 366, width, 25, SOFT)
            else:
                for offset in range(-1,3):
                    idx = line + offset
                    if 0 <= idx < len(data['lyrics']):
                        if offset==0:
                            self.active_lyric(data['lyrics'][idx],x,width)
                        else:
                            self.label(data['lyrics'][idx],x,363+offset*62,width,24,SOFT,False,21)
        else:
            y = 201 if self.mode == 1 else 260
            self.label(data['title'] or 'Sans titre', x, y, width, 58, bold=True, minimum=30)
            self.label(data['artist'], x, y+88, width, 34, minimum=24)
            self.label(data['album'], x, y+143, width, 23, SOFT)
            if self.mode == 1:
                for i, (name, value) in enumerate([(k,v) for k,v in quality(data['quality']) if v][:4]):
                    self.label(name, x+i%2*315, 425+i//2*75, 300, 14, SOFT, True)
                    self.label(value, x+i%2*315, 447+i//2*75, 300, 24, self.accent, True)
            elif data['next']:
                self.label('À SUIVRE', x, 499, width, 14, SOFT, True)
                self.label(data['next'], x, 527, width, 24)
        self.label(clock(ms), 72, 638, 100, 19)
        self.label(clock(data['duration']) if data['duration'] else '–:––', 1134, 638, 120, 19, SOFT)
        ratio = ms / data['duration'] if data['duration'] else 0
        wave = data['wave']
        if wave:
            for i in range(190):
                h = 4+wave[i*len(wave)//190]*42//255
                pg.draw.rect(self.screen, self.accent if i<ratio*190 else SOFT, (171+i*5,649-h//2,3,h))
        else:
            pg.draw.rect(self.screen, (63, 84, 84), (171,647,950,5))
            pg.draw.rect(self.screen, self.accent, (171,647,int(950*ratio),5))
        return True


def backend(requested):
    if requested != 'auto':
        return requested
    if (sys.platform.startswith('linux') and not os.getenv('DISPLAY')
            and not os.getenv('WAYLAND_DISPLAY') and not os.getenv('SDL_VIDEODRIVER')):
        return 'kmsdrm'
    return 'desktop'


def video_drivers():
    """Query the SDL actually linked to pygame, without requesting DRM master."""
    try:
        sdl = ctypes.CDLL(pg.base.__file__)
        sdl.SDL_GetVideoDriver.restype = ctypes.c_char_p
        return {(sdl.SDL_GetVideoDriver(i) or b'').decode('ascii').lower()
                for i in range(sdl.SDL_GetNumVideoDrivers())}
    except (AttributeError, OSError, UnicodeError):
        return None


def hdmi_status(root=Path('/sys/class/drm')):
    """None means no trustworthy HDMI signal information. Let SDL decide."""
    states = []
    for path in sorted(root.glob('card*-HDMI-*/status')):
        card = path.parent.name.partition('-')[0][4:]
        try:
            status = path.read_text().strip()
        except OSError:
            continue
        if card.isdigit() and status in ('connected', 'disconnected'):
            states.append((card, status))
    return next((card for card, status in states if status == 'connected'),
                '' if states else None)


class MissingCard(ValueError):
    pass


def diagnose(driver, dev=Path('/dev')):
    if pg.version.vernum[0] < 2 or pg.get_sdl_version()[0] != 2:
        raise ValueError('Installer python3-pygame avec SDL2.')
    if driver != 'kmsdrm':
        return
    drivers = video_drivers()
    if drivers is not None and 'kmsdrm' not in drivers:
        raise ValueError('Le SDL2 de pygame ne contient pas le pilote KMSDRM.')
    cards = list((dev/'dri').glob('card[0-9]*'))
    if not cards:
        raise MissingCard('Aucune carte DRM. Vérifier le pilote vc4-kms-v3d et /dev/dri.')
    hdmi = hdmi_status()
    if hdmi:
        cards = [dev/'dri'/('card'+hdmi)]
    if not any(os.access(card, os.R_OK | os.W_OK) for card in cards):
        raise ValueError('Accès en lecture et écriture à la carte DRM requis pour le compte TV.')
    if not any(os.access(event, os.R_OK) for event in (dev/'input').glob('event*')):
        print('Clavier local indisponible. Le changement de vue à distance reste possible.', flush=True)
    if hdmi == '':
        print('En attente d’un écran HDMI.', flush=True)


def open_screen(driver, card):
    if driver == 'kmsdrm':
        os.environ['SDL_VIDEODRIVER'] = 'kmsdrm'
        if card and pg.get_sdl_version() >= (2,24,0):
            os.environ['SDL_KMSDRM_DEVICE_INDEX'] = card
    pg.display.init()
    screen = pg.display.set_mode(SIZE, pg.FULLSCREEN | pg.SCALED)
    pg.display.set_caption('SupraBox')
    pg.mouse.set_visible(False)
    return screen


def run(driver, mode, stop, inbox, energy_mode=None):
    view = View(None, mode)
    card = None
    next_probe = 0
    warning = None
    while not stop.is_set():
        try:
            if driver == 'kmsdrm' and (not view.screen or time.monotonic() >= next_probe):
                next_probe = time.monotonic() + 3
                detected = hdmi_status()
                if detected != card:
                    pg.display.quit()
                    view.screen = None
                    card = detected
                    print('Écran HDMI déconnecté.' if card == '' else 'Réouverture de la sortie HDMI.', flush=True)
                if card == '':
                    stop.wait(3)
                    continue
            if view.screen is None:
                view.screen = open_screen(driver, card)
                view.last = warning = None
            state = energy_mode[0] if energy_mode else 'awake'
            event = pg.event.wait(1000 if state=='eco' else 45 if view.outgoing else 200)
            if event.type == pg.QUIT:
                break
            if event.type == pg.KEYDOWN:
                if event.key in (pg.K_ESCAPE, pg.K_q):
                    break
                if event.key in (pg.K_RIGHT,pg.K_RETURN,pg.K_LEFT):
                    view.mode = (view.mode + (-1 if event.key==pg.K_LEFT else 1)) % len(MODES)
                    view.paused = time.monotonic()
            if event.type == pg.WINDOWEXPOSED:
                view.last = None
            if state != 'awake':
                if view.last != ('black',):
                    view.screen.fill((0,0,0))
                    pg.display.flip()
                    view.last = ('black',)
                if state == 'eco':
                    view.artwork(None)
                continue
            if view.frame(inbox[0],time.monotonic()):
                pg.display.flip()
        except pg.error as exc:
            if driver != 'kmsdrm':
                raise
            if warning != str(exc):
                warning = str(exc)
                print(f'KMSDRM indisponible ({exc}). Vérifier la connexion HDMI et la disponibilité de la carte DRM.', flush=True)
            pg.display.quit()
            view.screen = None
            next_probe = 0
            stop.wait(5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=MODES, default=MODES[0])
    parser.add_argument('--backend', choices=('auto','kmsdrm','desktop'), default='auto')
    parser.add_argument('--check', action='store_true', help='Vérifier les prérequis sans ouvrir l’écran')
    args = parser.parse_args()
    driver = backend(args.backend)
    waiting = False
    while True:
        try:
            diagnose(driver)
            break
        except MissingCard as exc:
            if args.check:
                parser.exit(1, str(exc)+'\n')
            if not waiting:
                print(str(exc)+' Nouvel essai toutes les 5 s.', flush=True)
                waiting = True
            time.sleep(5)
        except ValueError as exc:
            parser.exit(1, str(exc)+'\n')
    if args.check:
        print(f'Précontrôle {driver} réussi. Accès exclusif et rendu à vérifier au lancement.')
        return
    pg.font.init()
    stop = threading.Event()
    try:
        inbox = [(None,None,0)]
        energy_mode = ['awake']
        threading.Thread(target=poll, args=(stop,inbox,energy_mode), daemon=True).start()
        run(driver, MODES.index(args.mode), stop, inbox, energy_mode)
    finally:
        stop.set()
        pg.quit()


if __name__ == '__main__':
    main()
