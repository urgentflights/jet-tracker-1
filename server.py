#!/usr/bin/env python3
"""ParaFlight Jet Tracker 1 - backend.
Polls free public ADS-B APIs (adsb.lol, fallback opendata.adsb.fi) for the tails in data/fleet.json,
detects takeoffs/landings, keeps last-seen state + event history (Postgres / Key Value / file, see store.py),
and serves the static app in public/.  Run: python3 server.py [port]"""
import json, math, os, re, sys, threading, time, urllib.request, urllib.parse, gzip, traceback
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from store import Store
import http.cookies
import auth as A, auth_pages as P, mailer
import datetime, csv, io
try:
    from zoneinfo import ZoneInfo; TZ_NY = ZoneInfo('America/New_York')
except Exception:
    TZ_NY = datetime.timezone(datetime.timedelta(hours=-5))

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data'); PUB = os.path.join(ROOT, 'public')
FLEET = os.path.join(DATA, 'fleet.json')
SEED_STATE = os.path.join(DATA, 'state.json')            # committed seed of last-known positions (read-only)
RUNTIME = os.path.join(DATA, 'runtime', 'history.json')   # local working copy (gitignored)
POLL_S = int(os.environ.get('POLL_SECONDS', '30'))
UA = 'ParaFlightJetTracker1/2.0 (small private fleet tracker, ~1 req/30s)'
SOURCES = [('adsb.lol', 'https://api.adsb.lol/v2/hex/{}'),
           ('adsb.fi', 'https://opendata.adsb.fi/api/v2/hex/{}')]
TRAIL_MAX = 400
LOSS_S = 600          # airborne plane unheard this long -> decide landed (low, near airport) or lost at altitude
RETRACT_S = 1500      # an inferred landing is withdrawn if the plane reappears airborne within this many seconds
EVENTS_MEM = 80000
RETAIN_DAYS = int(os.environ.get('RETAIN_DAYS', '90'))   # events older than this are pruned (>= 30 days required)
BLOCK_PAD_MIN = 12   # block time estimate = airborne time + taxi allowance

def log(*a): print(*a, flush=True)

lock = threading.Lock()
fleet = {'operators': [], 'tails': []}; fleet_mtime = 0
state = {'planes': {}, 'lastPoll': None, 'lastSuccess': None, 'lastSource': None, 'lastError': None,
         'started': time.time(), 'polls': 0, 'pollErrors': 0}
events = []           # chronological list of event dicts
event_keys = set()
src_health = {n: {'fails': 0, 'retryAt': 0, 'lastOk': None, 'lastError': None} for n, _ in SOURCES}

# ---------------------------------------------------------------- airports (OurAirports subset, grid index)
AP = json.load(open(os.path.join(DATA, 'airports.json')))
GRID = {}; AP_BY_CODE = {_a[0]: _a for _a in AP}
for _a in AP: GRID.setdefault((int(math.floor(_a[6])), int(math.floor(_a[7]))), []).append(_a)
def nm(lat1, lon1, lat2, lon2):
    p = math.pi / 180
    a = math.sin((lat2-lat1)*p/2)**2 + math.cos(lat1*p)*math.cos(lat2*p)*math.sin((lon2-lon1)*p/2)**2
    return 2 * 3440.065 * math.asin(math.sqrt(min(1, a)))
def nearest_airport(lat, lon, maxnm=40, minsize=1):
    if lat is None or lon is None: return None
    best = None; r = 1 if maxnm <= 50 else 2
    cy, cx = int(math.floor(lat)), int(math.floor(lon))
    for dy in range(-r, r + 1):
        for dx in range(-r, r + 1):
            for a in GRID.get((cy + dy, cx + dx), ()):
                if a[8] < minsize: continue
                d = nm(lat, lon, a[6], a[7])
                score = d - (1.5 if a[8] >= 2 else 0)  # prefer real airports over tiny strips when close
                if d <= maxnm and (best is None or score < best[0]): best = (score, d, a)
    if not best: return None
    a = best[2]
    return {'code': a[0], 'iata': a[1], 'name': a[2], 'city': a[3], 'region': a[4], 'country': a[5], 'distNm': round(best[1], 1), 'lat': a[6], 'lon': a[7]}

# ---------------------------------------------------------------- fleet
def faa_hex(tail):
    n = tail.upper().lstrip('N')
    url = 'https://registry.faa.gov/AircraftInquiry/Search/NNumberResult?nNumberTxt=' + n
    html = urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=20).read().decode('utf-8', 'replace')
    m = re.search(r'Mode S Code \(Base 16 / Hex\)</td>\s*<td[^>]*>\s*([0-9A-Fa-f]{6})', html)
    return m.group(1).lower() if m else None

def load_fleet():
    global fleet, fleet_mtime
    mt = os.path.getmtime(FLEET)
    if mt == fleet_mtime: return
    try: f = json.load(open(FLEET))
    except Exception as e:
        log('fleet.json unreadable (keeping previous list):', e); fleet_mtime = mt; return
    changed = False
    for t in f['tails']:
        t['tail'] = t['tail'].upper().strip()
        if not t.get('hex'):
            try:
                h = faa_hex(t['tail'])
                if h: t['hex'] = h; t.setdefault('source', 'FAA registry (auto)'); changed = True; log('hex', t['tail'], h)
            except Exception as e: log('FAA lookup failed', t['tail'], e)
            time.sleep(1)
        if t.get('hex'): t['hex'] = t['hex'].lower()
    if changed:
        try: json.dump(f, open(FLEET, 'w'), indent=1)
        except Exception as e: log('could not write fleet.json', e)
    fleet = f; fleet_mtime = os.path.getmtime(FLEET)

# ---------------------------------------------------------------- ADS-B fetch with failover + backoff
def _get(tpl, hexes):
    req = urllib.request.Request(tpl.format(','.join(hexes)), headers={'User-Agent': UA, 'Accept-Encoding': 'gzip'})
    with urllib.request.urlopen(req, timeout=20) as r:
        b = r.read()
        if r.headers.get('Content-Encoding') == 'gzip': b = gzip.decompress(b)
    j = json.loads(b)
    if not isinstance(j, dict) or not isinstance(j.get('ac', []), list): raise ValueError('unexpected response shape')
    if 'ac' not in j and 'now' not in j: raise ValueError('response missing "ac"')
    return [a for a in (j.get('ac') or []) if isinstance(a, dict)]

def fetch(hexes):
    """Returns (source_name, aircraft_list, error). Tries the healthiest source first; a source that fails is
    backed off exponentially (30 s .. 10 min). A chunk that fails on one source is retried on the next."""
    now = time.time()
    order = sorted(SOURCES, key=lambda s: (src_health[s[0]]['retryAt'] > now, src_health[s[0]]['fails']))
    out, used, errs = [], [], []
    for i in range(0, len(hexes), 100):
        chunk = hexes[i:i + 100]; got = False
        for name, tpl in order:
            h = src_health[name]
            if h['retryAt'] > now and any(src_health[n]['retryAt'] <= now for n, _ in SOURCES): continue
            try:
                out += _get(tpl, chunk); got = True
                h.update(fails=0, retryAt=0, lastOk=time.time())
                if name not in used: used.append(name)
                break
            except Exception as e:
                h['fails'] += 1; h['lastError'] = f'{type(e).__name__}: {e}'[:200]
                h['retryAt'] = time.time() + min(600, 30 * 2 ** (h['fails'] - 1))
                errs.append(f'{name}: {h["lastError"]}')
        if not got: return None, out, '; '.join(errs) or 'all sources failed'
        time.sleep(1.2)
    return '+'.join(used), out, ('; '.join(errs) or None)

def num(v): return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None

# ---------------------------------------------------------------- events
def ap_brief(ap):
    return {k: ap[k] for k in ('code', 'iata', 'name', 'city', 'region', 'country', 'distNm', 'lat', 'lon') if k in ap} if ap else None

def lifeguard_reason(a, tail):
    """Medevac / lifeguard detection (conservative, see README):
    1. ADS-B emergency/priority status == 'lifeguard' (readsb 'emergency' field), set by the crew on the transponder.
    2. Callsign (ADS-B 'flight', trimmed, upper-case) starts with 'LIFEGUARD' or 'LIFEGRD'.
    3. Callsign is exactly this aircraft's registered tail with an 'L' lifeguard marker: tail + 'L' (N123AB -> N123ABL,
       only if the tail itself does not already end in L) or 'L' + tail without the N (N123AB -> L123AB).
    Callsigns that merely contain an L, and operator ICAO prefixes, are deliberately NOT used (too many false positives)."""
    if str(a.get('emergency') or '').lower() == 'lifeguard': return 'ADS-B status: lifeguard'
    cs = (a.get('flight') or '').strip().upper().replace(' ', '')
    if not cs: return None
    if cs.startswith('LIFEGUARD') or cs.startswith('LIFEGRD'): return f'callsign {cs}'
    t = (tail or '').upper()
    if t:
        if not t.endswith('L') and cs == t + 'L': return f'callsign {cs} (tail + L)'
        if t.startswith('N') and len(t) > 2 and cs == 'L' + t[1:]: return f'callsign {cs} (L + tail)'
    return None

def add_event(p, kind, ts, ap, how, inferred, new_events):
    if kind == 'takeoff': p['_flightLg'] = p.get('_lgNow')       # a new flight starts: lifeguard only if seen now
    lg = p.get('_flightLg') or (p.get('_lgNow') if kind == 'landing' else None)
    e = {'hex': p['hex'], 'tail': p.get('tail'), 'kind': kind, 'ts': round(float(ts), 3), 'ap': ap_brief(ap),
         'lat': p.get('lat'), 'lon': p.get('lon'), 'altFt': p.get('altFt'), 'how': how, 'inferred': bool(inferred)}
    if lg: e['lifeguard'] = True; e['lifeguardReason'] = lg
    k = (e['hex'], kind, e['ts'])
    if k in event_keys or not event_ok(e): return e
    event_keys.add(k); events.append(e); new_events.append(e)
    if len(events) > EVENTS_MEM: del events[:len(events) - EVENTS_MEM]
    info = dict(ap_brief(ap) or {}, ts=e['ts'], how=how, inferred=bool(inferred), lifeguard=bool(lg))
    if kind == 'landing': p['lastLanding'] = info; p['_flightLg'] = None
    else: p['lastTakeoff'] = info; p['from'] = info
    log('event', kind, p.get('tail'), (ap or {}).get('code'), how, time.strftime('%H:%M:%S', time.localtime(ts)))
    return e

def remove_event(e, deleted):
    try: events.remove(e)
    except ValueError: pass
    event_keys.discard((e['hex'], e['kind'], e['ts'])); deleted.append(e)

def recompute_last(p):
    """After a retraction, point lastLanding/lastTakeoff back at the newest remaining event."""
    for kind, key in (('landing', 'lastLanding'), ('takeoff', 'lastTakeoff')):
        last = next((e for e in reversed(events) if e['hex'] == p['hex'] and e['kind'] == kind), None)
        if last: p[key] = dict(last['ap'] or {}, ts=last['ts'], how=last['how'], inferred=last['inferred'])
        else: p.pop(key, None)
    if p.get('lastTakeoff'): p['from'] = p['lastTakeoff']
    else: p.pop('from', None)

def is_ground(a, alt, gs):
    if a.get('alt_baro') == 'ground': return True
    # some transponders never set the ground bit: very slow and right at an airport counts as on the ground
    if gs is not None and gs < 35 and (alt is None or alt < 9000):
        ap = nearest_airport(a['lat'], a['lon'], 2.5, 1)
        if ap: return True
    return False

def process_sample(p, a, src, now, new_events, deleted):
    ts = now - (num(a.get('seen_pos')) or 0)
    gs = num(a.get('gs'))
    altb = a.get('alt_baro')
    alt = num(altb) if altb != 'ground' else None
    if alt is None and altb != 'ground': alt = num(a.get('alt_geom'))
    ground = is_ground(a, alt, gs)
    prev_ts = p.get('ts')
    p.update({'lat': a['lat'], 'lon': a['lon'], 'ts': ts, 'onGround': ground, 'altFt': None if ground else alt, 'gsKt': gs,
              'track': num(a.get('track')) if num(a.get('track')) is not None else num(a.get('true_heading')),
              'vsFpm': num(a.get('baro_rate')) if num(a.get('baro_rate')) is not None else num(a.get('geom_rate')),
              'callsign': (a.get('flight') or '').strip() or None, 'squawk': a.get('squawk'), 'type': a.get('t') or p.get('type'), 'source': src})
    p.setdefault('firstSeen', ts)
    p['_lgNow'] = lifeguard_reason(a, p.get('tail'))
    low = ground or (alt is not None and alt < 4000)
    ap_close = nearest_airport(a['lat'], a['lon'], 6, 1) if low else None
    p['near'] = ap_close or nearest_airport(a['lat'], a['lon'], 60, 2)
    if low and ap_close and (ground or (p.get('vsFpm') or 0) < 0): p['lastAirport'] = dict(ap_close, ts=ts)
    phase = p.get('phase')
    if ground:
        gap = nearest_airport(a['lat'], a['lon'], 5, 1)
        if phase == 'air':
            add_event(p, 'landing', ts, gap, 'ground-flag', False, new_events)
        elif phase == 'lost-air':
            add_event(p, 'landing', ts, gap, 'reappeared-on-ground', True, new_events)
        elif phase == 'ground' and p.get('groundAirport') and gap and gap['code'] != p['groundAirport'].get('code') \
                and prev_ts and ts - prev_ts > 1800:
            # parked somewhere else than last time with nobody hearing the trip: landed unseen
            add_event(p, 'landing', ts, gap, 'moved-while-unheard', True, new_events)
        if gap: p['groundAirport'] = dict(gap, ts=ts)
        p['phase'] = 'ground'; p['pendingInferred'] = None
    else:
        pend = p.get('pendingInferred')
        if phase == 'ground' and pend and prev_ts and ts - prev_ts < RETRACT_S:
            # we guessed "landed" after losing the signal, but it is still flying: withdraw that guess
            e = next((x for x in reversed(events) if x['hex'] == p['hex'] and x['kind'] == 'landing' and x['ts'] == pend), None)
            if e: remove_event(e, deleted); recompute_last(p); log('retracted inferred landing', p.get('tail'))
            p['phase'] = 'air'; p['pendingInferred'] = None
        elif phase == 'ground':
            origin = p.get('groundAirport')
            oa = AP_BY_CODE.get((origin or {}).get('code'))
            far = bool(oa and nm(a['lat'], a['lon'], oa[6], oa[7]) > 60)
            unheard = prev_ts is not None and ts - prev_ts > 900
            climbing_near = alt is not None and alt < 4000 and (p.get('vsFpm') or 0) > 300 and ap_close
            if (far or origin is None) and climbing_near:
                add_event(p, 'takeoff', ts, ap_close, 'first-seen-climbing', True, new_events)
            elif far and unheard and ts - prev_ts > 6 * 3600:
                pass  # parked long ago somewhere else, now flying far away: real origin unknown, record nothing
            else:
                if origin is None and alt is not None and alt < 3000: origin = ap_close
                add_event(p, 'takeoff', ts, origin, 'first-seen-airborne' if unheard else 'ground-flag', unheard or far, new_events)
            p['phase'] = 'air'; p['pendingInferred'] = None
        elif phase is None:
            # first sample ever and already flying: if it is low, climbing and near a field, call it a takeoff
            if alt is not None and alt < 2500 and (p.get('vsFpm') or 0) > 300 and ap_close:
                add_event(p, 'takeoff', ts, ap_close, 'first-seen-climbing', True, new_events)
            p['phase'] = 'air'
        else:
            p['phase'] = 'air'
    if p['_lgNow'] and not ground: p['_flightLg'] = p['_lgNow']   # sticky for the rest of this flight
    lg = p['_lgNow'] or (None if ground else p.get('_flightLg'))
    p['lifeguard'] = bool(lg); p['lifeguardReason'] = lg
    tr = p.get('trail') or []
    if ground: tr = []
    else:
        if tr and ts - tr[-1][2] > 1800: tr = []
        if not tr or tr[-1][2] < ts - 20: tr.append([round(a['lat'], 4), round(a['lon'], 4), int(ts), alt])
        tr = tr[-TRAIL_MAX:]
    p['trail'] = tr

def check_signal_loss(p, now, new_events):
    if p.get('phase') != 'air' or not p.get('ts') or now - p['ts'] < LOSS_S: return False
    alt = p.get('altFt')
    ap = None
    if alt is None or alt < 3500:  # jets land at real airports: prefer a medium/large field within 10 nm
        ap = nearest_airport(p.get('lat'), p.get('lon'), 10, 2) or nearest_airport(p.get('lat'), p.get('lon'), 5, 1)
    if ap:
        # last heard low and close to an airport, then nothing: almost always a landing below receiver coverage
        e = add_event(p, 'landing', p['ts'] + 60, ap, 'signal-loss', True, new_events)
        p['phase'] = 'ground'; p['groundAirport'] = dict(ap, ts=e['ts']); p['pendingInferred'] = e['ts']
    else:
        p['phase'] = 'lost-air'
    return True

# ---------------------------------------------------------------- polling
def poll_once():
    load_fleet()
    tails = {t['hex']: t for t in fleet['tails'] if t.get('hex')}
    src, acs, err = fetch(sorted(tails))
    now = time.time()
    new_events, deleted, changed = [], [], {}
    with lock:
        state['lastPoll'] = now; state['polls'] += 1
        state['lastError'] = err if src is None else None   # a failover that still got data is not an error
        state['lastFailover'] = err if src is not None else state.get('lastFailover')
        if src is not None:
            state['lastSuccess'] = now; state['lastSource'] = src; state['lastCount'] = 0
            seen = set()
            for a in acs:
                try:
                    h = (a.get('hex') or '').lower().lstrip('~')
                    if h not in tails or num(a.get('lat')) is None or num(a.get('lon')) is None or h in seen: continue
                    if (num(a.get('seen_pos')) or 0) > 300: continue  # position too old to be useful
                    seen.add(h)
                    p = state['planes'].get(h) or {'hex': h}
                    p['tail'] = tails[h]['tail']
                    process_sample(p, a, src, now, new_events, deleted)
                    state['planes'][h] = p; changed[h] = p
                except Exception as e:
                    log('sample error', a.get('hex'), e)
            state['lastCount'] = len(seen)
            for h, p in state['planes'].items():
                try:
                    if h not in seen and check_signal_loss(p, now, new_events): changed[h] = p
                except Exception as e: log('loss check error', h, e)
        else:
            state['pollErrors'] += 1
        snap = {h: {k: v for k, v in p.items()} for h, p in changed.items()}
    if snap or new_events or deleted: store.save(planes=snap, events=new_events, deleted=deleted)

# ---------------------------------------------------------------- legs / reports / history
def ap_with_ll(ap):
    if not ap: return None
    d = dict(ap)
    if 'lat' not in d:
        a = AP_BY_CODE.get(d.get('code'))
        if a: d['lat'], d['lon'] = a[6], a[7]
    return d

def build_legs(evs):
    """Pair each takeoff with the next landing of the same aircraft. Unpaired landings become legs with an unknown
    origin; a takeoff not (yet) followed by a landing is an open leg (still flying or landing not heard)."""
    by = {}
    for e in sorted(evs, key=lambda e: e['ts']): by.setdefault(e['hex'], []).append(e)
    legs = []
    for h, lst in by.items():
        pend = None; prev_land = None
        for e in lst:
            if e['kind'] == 'takeoff':
                if pend: legs.append(mk_leg(pend, None))
                pend = e
            else:
                if pend and e['ts'] - pend['ts'] < 20 * 3600: legs.append(mk_leg(pend, e))
                else:
                    if pend: legs.append(mk_leg(pend, None))
                    lg = mk_leg(None, e)
                    # takeoff not heard: if we saw it land somewhere else earlier (and nothing since), that was the origin
                    if not pend and prev_land and (prev_land.get('ap') or {}).get('code') != (e.get('ap') or {}).get('code') and e['ts'] - prev_land['ts'] < 7 * 86400:
                        lg['from'] = ap_with_ll(prev_land['ap']); lg['fromPrior'] = True
                    legs.append(lg)
                pend = None; prev_land = e
        if pend: legs.append(mk_leg(pend, None))
    legs.sort(key=lambda l: l['off'] or l['on'])
    return legs

def mk_leg(t, l):
    e = t or l
    air = (l['ts'] - t['ts']) if t and l else None
    return {'tail': e.get('tail'), 'hex': e['hex'], 'from': ap_with_ll(t['ap']) if t else None, 'to': ap_with_ll(l['ap']) if l else None,
            'off': t['ts'] if t else None, 'on': l['ts'] if l else None,
            'offInferred': bool(t and t.get('inferred')), 'onInferred': bool(l and l.get('inferred')),
            'airMin': round(air / 60) if air is not None else None,
            'blockMin': round(air / 60 + BLOCK_PAD_MIN) if air is not None else None,
            'lifeguard': bool((t and t.get('lifeguard')) or (l and l.get('lifeguard'))), 'open': l is None, 'fromPrior': False}

def ny_day_bounds(date_str):
    if date_str: d = datetime.date.fromisoformat(date_str)
    else: d = datetime.datetime.now(TZ_NY).date() - datetime.timedelta(days=1)
    start = datetime.datetime(d.year, d.month, d.day, tzinfo=TZ_NY)
    end = start + datetime.timedelta(days=1)
    return d, start.timestamp(), end.timestamp()

def fleet_report(date_str):
    d, t0, t1 = ny_day_bounds(date_str)
    with lock: evs = [e for e in events if t0 - 20 * 3600 <= e['ts'] < t1 + 20 * 3600]
    legs = [l for l in build_legs(evs) if t0 <= (l['on'] or l['off']) < t1]
    tails = {t['tail']: t for t in fleet['tails']}
    ops = {o['id']: o for o in fleet['operators']}
    out = {}
    for l in legs:
        t = tails.get(l['tail']) or {'op': '?'}
        o = out.setdefault(t['op'], {'op': t['op'], 'name': (ops.get(t['op']) or {}).get('name', t['op']), 'tails': {}, 'legs': 0, 'blockMin': 0, 'airMin': 0, 'lifeguard': 0})
        tt = o['tails'].setdefault(l['tail'], {'tail': l['tail'], 'type': t.get('model'), 'legs': [], 'blockMin': 0, 'airMin': 0, 'lifeguard': 0})
        tt['legs'].append(l)
        for x in (tt, o):
            x['blockMin'] += l['blockMin'] or 0; x['airMin'] += l['airMin'] or 0; x['lifeguard'] += 1 if l['lifeguard'] else 0
        o['legs'] += 1
    opl = sorted(out.values(), key=lambda o: o['name'].lower())
    for o in opl: o['tails'] = sorted(o['tails'].values(), key=lambda t: t['tail'])
    with lock: first = min((e['ts'] for e in events), default=None)
    return {'date': d.isoformat(), 'tz': 'America/New_York', 'start': t0, 'end': t1, 'trackingSince': first,
            'totals': {'legs': len(legs), 'blockMin': sum(o['blockMin'] for o in opl), 'airMin': sum(o['airMin'] for o in opl),
                       'tails': sum(len(o['tails']) for o in opl), 'operators': len(opl), 'lifeguard': sum(o['lifeguard'] for o in opl)},
            'blockPadMin': BLOCK_PAD_MIN, 'operators': opl}

def tail_history(tail, days):
    cut = time.time() - days * 86400
    with lock:
        evs = [e for e in events if e.get('tail') == tail and e['ts'] >= cut - 20 * 3600]
        first = min((e['ts'] for e in events), default=None)
    legs = [l for l in build_legs(evs) if (l['on'] or l['off']) >= cut]
    return {'tail': tail, 'days': days, 'since': cut, 'trackingSince': first, 'legs': legs[::-1],
            'totals': {'legs': len(legs), 'blockMin': sum(l['blockMin'] or 0 for l in legs), 'airMin': sum(l['airMin'] or 0 for l in legs),
                       'lifeguard': sum(1 for l in legs if l['lifeguard']),
                       'airports': len({(l['to'] or {}).get('code') for l in legs if l['to']} | {(l['from'] or {}).get('code') for l in legs if l['from']})}}

def history_csv(h):
    b = io.StringIO(); w = csv.writer(b)
    w.writerow(['tail', 'from', 'from_name', 'to', 'to_name', 'takeoff_local', 'landing_local', 'airborne_min', 'block_min_est', 'takeoff_inferred', 'landing_inferred', 'lifeguard', 'origin_from_prior_landing'])
    f = lambda ts: datetime.datetime.fromtimestamp(ts, TZ_NY).strftime('%Y-%m-%d %H:%M %Z') if ts else ''
    for l in h['legs']:
        w.writerow([h['tail'], (l['from'] or {}).get('code', ''), (l['from'] or {}).get('name', ''), (l['to'] or {}).get('code', ''), (l['to'] or {}).get('name', ''),
                    f(l['off']), f(l['on']), l['airMin'] if l['airMin'] is not None else '', l['blockMin'] if l['blockMin'] is not None else '',
                    l['offInferred'], l['onInferred'], l['lifeguard'], l.get('fromPrior', False)])
    return b.getvalue()

_last_prune = 0
def prune_old():
    global _last_prune
    if time.time() - _last_prune < 3600: return
    _last_prune = time.time(); cut = time.time() - RETAIN_DAYS * 86400
    with lock:
        old = [e for e in events if e['ts'] < cut]
        for e in old: remove_event(e, [])
    if old: log('pruned', len(old), 'events older than', RETAIN_DAYS, 'days'); store.save(deleted=old)

def poller():
    while True:
        t0 = time.time()
        try: poll_once(); prune_old()
        except BaseException as e:  # never let the poller thread die
            log('poll error', e); traceback.print_exc()
            state['lastError'] = f'{type(e).__name__}: {e}'[:300]; state['pollErrors'] += 1
        time.sleep(max(5, POLL_S - (time.time() - t0)))

# ---------------------------------------------------------------- history load / merge
def merge_plane(a, b):
    """Merge two copies of one plane's state: newest position wins, newest landing/takeoff wins."""
    if not a: return dict(b)
    if not b: return dict(a)
    base, other = (dict(a), b) if (a.get('ts') or 0) >= (b.get('ts') or 0) else (dict(b), a)
    for k in ('lastLanding', 'lastTakeoff', 'from', 'groundAirport', 'lastAirport'):
        if (other.get(k) or {}).get('ts', 0) > (base.get(k) or {}).get('ts', 0): base[k] = other[k]
    if other.get('firstSeen') and (not base.get('firstSeen') or other['firstSeen'] < base['firstSeen']): base['firstSeen'] = other['firstSeen']
    return base

purge = []
def event_ok(e):
    """Drop impossible events (position far from the airport it was matched to), e.g. from stale seed data."""
    ap = e.get('ap') or {}
    if e.get('lat') is None or not ap: return True
    a = AP_BY_CODE.get(ap.get('code'))
    alat, alon = (ap['lat'], ap['lon']) if 'lat' in ap else (a[6], a[7]) if a else (None, None)
    return alat is None or nm(e['lat'], e['lon'], alat, alon) <= 150

def on_backend_load(planes, evs, name):
    with lock:
        for h, p in (planes or {}).items():
            if isinstance(p, dict): state['planes'][h] = merge_plane(state['planes'].get(h), p)
        added = 0
        for e in evs or []:
            try:
                if not event_ok(e): purge.append(e); continue
                k = (e['hex'], e['kind'], round(float(e['ts']), 3))
                if k in event_keys: continue
                event_keys.add(k); events.append(e); added += 1
            except Exception: pass
        if added:
            events.sort(key=lambda e: e['ts'])
            if len(events) > EVENTS_MEM: del events[:len(events) - EVENTS_MEM]
        return {h: dict(p) for h, p in state['planes'].items()}, list(events)

def seed_from_committed_state():
    if not os.path.exists(SEED_STATE): return
    try:
        s = json.load(open(SEED_STATE))
        for h, p in (s.get('planes') or {}).items():
            p.pop('_wasGround', None)
            if 'phase' not in p: p['phase'] = 'ground' if p.get('onGround') else 'lost-air'
            state['planes'][h] = merge_plane(state['planes'].get(h), p)
    except Exception as e: log('seed state load failed', e)

store = Store(RUNTIME, on_backend_load)

# ---------------------------------------------------------------- HTTP
def public_plane(p):
    d = {k: v for k, v in p.items() if not k.startswith('_') and k != 'pendingInferred'}
    d.setdefault('lifeguard', False); d.setdefault('lifeguardReason', None)
    return d

def health():
    now = time.time(); ls = state.get('lastSuccess')
    age = round(now - ls, 1) if ls else None
    status = 'ok' if age is not None and age < POLL_S * 4 else 'stale' if age is not None and age < 600 else 'down'
    if age is None and now - state['started'] < 120: status = 'starting'
    return {'status': status, 'lastSuccessAgeSec': age, 'lastPollAgeSec': round(now - state['lastPoll'], 1) if state.get('lastPoll') else None,
            'source': state.get('lastSource'), 'lastError': state.get('lastError'), 'pollSeconds': POLL_S,
            'aircraftHeardLastPoll': state.get('lastCount'), 'trackedTails': len(fleet['tails']), 'polls': state['polls'],
            'pollErrors': state['pollErrors'], 'uptimeSec': round(now - state['started']), 'events': len(events),
            'sources': {n: {'fails': h['fails'], 'backoffSec': max(0, round(h['retryAt'] - now)), 'lastOkAgeSec': round(now - h['lastOk']) if h['lastOk'] else None, 'lastError': h['lastError']} for n, h in src_health.items()},
            'storage': store.describe(), 'authStorage': AUTH.health(), 'mail': mailer.provider() if mailer.configured() else None}

class H(SimpleHTTPRequestHandler):
    def __init__(s, *a, **k): super().__init__(*a, directory=PUB, **k)
    def log_message(s, *a): pass
    def send_json(s, obj, code=200, extra=None):
        b = json.dumps(obj, separators=(',', ':')).encode()
        s.send_response(code); s.send_header('Content-Type', 'application/json'); s.send_header('Cache-Control', 'no-store')
        for k, v in (extra or {}).items(): s.send_header(k, v)
        if s.path.split('?')[0] == '/healthz': s.send_header('Access-Control-Allow-Origin', '*')
        s.send_header('Content-Length', str(len(b))); s.end_headers(); s.wfile.write(b)
    def end_headers(s):
        if not getattr(s, '_cc', False) and not s.path.startswith('/api/') and s.path != '/healthz': s.send_header('Cache-Control', 'private, no-cache')
        s.send_header('X-Content-Type-Options', 'nosniff'); s.send_header('X-Frame-Options', 'DENY'); s.send_header('Referrer-Policy', 'same-origin')  # never sends the reset token off-site; no-referrer would make browsers send Origin: null on POST
        super().end_headers()
    # ---- auth helpers
    def cookie(s, name):
        c = http.cookies.SimpleCookie()
        try: c.load(s.headers.get('Cookie') or '')
        except Exception: return None
        return c[name].value if name in c else None
    def user(s):
        if not hasattr(s, '_user'): s._user = AUTH.session_user(s.cookie(A.COOKIE))
        return s._user
    def ip(s):
        xff = [x.strip() for x in (s.headers.get('X-Forwarded-For') or '').split(',') if x.strip()]
        return xff[-1] if xff else s.client_address[0]
    def is_https(s): return s.headers.get('X-Forwarded-Proto', '').lower() == 'https' or bool(os.environ.get('RENDER'))
    def cookie_hdr(s, val, max_age):
        p = [f'{A.COOKIE}={val}', 'Path=/', 'HttpOnly', 'SameSite=Lax']
        if s.is_https(): p.append('Secure')
        if max_age is not None: p.append(f'Max-Age={int(max_age)}')
        return '; '.join(p)
    def send_html(s, html, code=200, headers=()):
        b = html.encode(); s._cc = True
        s.send_response(code); s.send_header('Content-Type', 'text/html; charset=utf-8'); s.send_header('Cache-Control', 'no-store')
        for k, v in headers: s.send_header(k, v)
        s.send_header('Content-Length', str(len(b))); s.end_headers(); s.wfile.write(b)
    def redirect(s, loc, headers=()):
        s._cc = True; s.send_response(303); s.send_header('Location', loc); s.send_header('Cache-Control', 'no-store')
        for k, v in headers: s.send_header(k, v)
        s.send_header('Content-Length', '0'); s.end_headers()
    def same_origin(s):
        o = s.headers.get('Origin') or s.headers.get('Referer') or ''
        if not o or o == 'null': return False
        return urllib.parse.urlparse(o).netloc.lower() == (s.headers.get('Host') or '').lower()
    def body(s):
        n = int(s.headers.get('Content-Length') or 0)
        if n > MAX_FORM: raise ValueError('request too large')
        return s.rfile.read(n) if n else b''
    def form(s):
        q = urllib.parse.parse_qs(s.body().decode('utf-8', 'replace'), keep_blank_values=True)
        return {k: v[0] for k, v in q.items()}
    def do_HEAD(s):
        if s.path.split('?')[0] == '/healthz':
            s.send_response(200); s.send_header('Content-Length', '0'); s.end_headers(); return
        if not s.user() and s.path.split('?')[0] not in PUBLIC_FILES:
            s.send_response(401); s.send_header('Content-Length', '0'); s.end_headers(); return
        return super().do_HEAD()
    def do_POST(s):
        try: return s.post()
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as e:
            log('http error', s.path, e); traceback.print_exc()
            try: s.send_json({'error': 'server error'}, 500)
            except Exception: pass
    def post(s):
        path = urllib.parse.urlparse(s.path).path
        if not s.same_origin(): return s.send_json({'error': 'cross-site request blocked'}, 403)
        if path == '/login':
            f = s.form(); email = (f.get('email') or '').strip().lower(); nxt = safe_next(f.get('next'))
            if AUTH.limited('login-ip:' + s.ip(), 20, 900) or AUTH.limited('login-em:' + email, 10, 900) or AUTH.limited('login-all', 300, 900):
                return s.send_html(P.login_page('Too many sign-in attempts. Wait 15 minutes and try again.', email=email, nxt=nxt), 429)
            u, err = AUTH.login(email, f.get('password') or '')
            if err: return s.send_html(P.login_page(err, email=email, nxt=nxt), 401 if 'Wrong' in err else 403)
            tok, age = AUTH.new_session(u['id'], f.get('remember') == '1')
            log('login', u['id'])
            return s.redirect(nxt, [('Set-Cookie', s.cookie_hdr(tok, age))])
        if path == '/signup':
            f = s.form(); email = (f.get('email') or '').strip().lower(); name = f.get('name') or ''
            if AUTH.limited('signup-ip:' + s.ip(), 10, 3600) or AUTH.limited('signup-all', 100, 3600):
                return s.send_html(P.signup_page('Too many sign-ups from here. Try again in an hour.', name, email), 429)
            u, err = AUTH.signup(name, email, f.get('password') or '', f.get('code') or '')
            if err: return s.send_html(P.signup_page(err, name, email, show_code=bool(f.get('code'))), 400)
            if u['status'] != 'active':
                return s.send_html(P.message_page('Thanks for signing up', 'Your account is waiting for the site admin to approve it. You can sign in once it is approved.'))
            tok, age = AUTH.new_session(u['id'], f.get('remember') == '1')
            return s.redirect('/', [('Set-Cookie', s.cookie_hdr(tok, age))])
        if path == '/forgot':
            f = s.form(); email = (f.get('email') or '').strip().lower()[:200]; ok = mailer.configured()
            if AUTH.limited('forgot-ip:' + s.ip(), 5, 900) or AUTH.limited('forgot-all', 100, 3600):
                return s.send_html(P.forgot_page(mail_ok=ok, email=email, err='Too many requests. Wait 15 minutes and try again.'), 429)
            u = AUTH.by_email(email)
            # same response whether or not the email is registered; at most 3 emails per address per hour
            if ok and u and u['status'] != 'restricted' and not AUTH.limited('forgot-em:' + email, 3, 3600):
                tok = AUTH.new_reset(u['id'], 'self')
                if tok:
                    link = public_base(s) + '/reset?token=' + tok
                    mailer.send_async(u['email'], 'Reset your ParaFlight Jet Tracker password',
                        f"Hi {u['name']},\n\nSomeone (hopefully you) asked to reset the password for your ParaFlight Jet Tracker account.\n\n"
                        f"Choose a new password here (the link works once, for 1 hour):\n{link}\n\nIf you didn't ask for this, ignore this email; your password stays the same.\n",
                        P.reset_email_html(u['name'], link))
            return s.send_html(P.forgot_page(done=True, mail_ok=ok))
        if path == '/reset':
            f = s.form(); tok = f.get('token') or ''
            if AUTH.limited('reset-ip:' + s.ip(), 20, 900): return s.send_html(P.reset_invalid_page(), 429)
            u0 = AUTH.check_reset(tok)
            if not u0: return s.send_html(P.reset_invalid_page(), 400)
            if (f.get('password') or '') != (f.get('password2') or ''): return s.send_html(P.reset_page(tok, u0['name'], "The two passwords don't match."), 400)
            u, err = AUTH.use_reset(tok, f.get('password') or '')
            if err: return s.send_html(P.reset_page(tok, u0['name'], err) if AUTH.check_reset(tok) else P.reset_invalid_page(), 400)
            if u['status'] != 'active':
                return s.send_html(P.message_page('Password updated', 'Your new password is saved. Your account is still waiting for the site admin to approve it; you can sign in once it is approved.'),
                                   headers=[('Set-Cookie', s.cookie_hdr('', 0))])
            tok2, age = AUTH.new_session(u['id'], False)
            u = dict(u, lastLogin=time.time()); AUTH._write('user', u['id'], u)
            return s.redirect('/', [('Set-Cookie', s.cookie_hdr(tok2, age))])
        if path == '/logout':
            AUTH.end_session(s.cookie(A.COOKIE))
            return s.redirect('/login?out=1', [('Set-Cookie', s.cookie_hdr('', 0)), ('Clear-Site-Data', '"cache"')])
        u = s.user()
        if not u: return s.send_json({'error': 'sign in required'}, 401)
        if path == '/api/account/delete':  # a user deleting their own account (password required; not the admin)
            if 'application/json' not in (s.headers.get('Content-Type') or ''): return s.send_json({'error': 'JSON required'}, 415)
            try: d = json.loads(s.body() or b'{}')
            except Exception: return s.send_json({'error': 'bad JSON'}, 400)
            if u['role'] == 'admin': return s.send_json({'error': "the admin account can't be deleted"}, 400)
            if AUTH.limited('del:' + u['id'], 5, 900) or not A.check_pw(str(d.get('password') or ''), u['pw']): return s.send_json({'error': 'wrong password'}, 403)
            AUTH.delete_user(u['id']); log('self-delete', u['id'])
            return s.send_json({'ok': True}, extra={'Set-Cookie': s.cookie_hdr('', 0)})
        if path.startswith('/api/admin/'):
            if u['role'] != 'admin': return s.send_json({'error': 'admin only'}, 403)
            if 'application/json' not in (s.headers.get('Content-Type') or ''): return s.send_json({'error': 'JSON required'}, 415)
            try: d = json.loads(s.body() or b'{}')
            except Exception: return s.send_json({'error': 'bad JSON'}, 400)
            if path == '/api/admin/settings':
                if 'requireApproval' in d: AUTH.set_setting('requireApproval', bool(d['requireApproval']))
                return s.send_json({'ok': True, 'requireApproval': AUTH.setting('requireApproval', False)})
            if path == '/api/admin/user':
                uid, act = str(d.get('id') or ''), d.get('action')
                if uid == u['id']: return s.send_json({'error': "you can't change your own account"}, 400)
                t = AUTH.user(uid)
                if not t: return s.send_json({'error': 'no such user'}, 404)
                if act == 'resetlink':
                    if t['status'] == 'restricted': return s.send_json({'error': 'restore this account first'}, 400)
                    tok = AUTH.new_reset(uid, 'admin:' + u['id']); log('admin', u['id'], 'resetlink', uid)
                    return s.send_json({'ok': True, 'link': public_base(s) + '/reset?token=' + tok, 'expires': time.time() + A.RESET_S})
                if act in ('approve', 'restore'): AUTH.set_status(uid, 'active')
                elif act == 'restrict': AUTH.set_status(uid, 'restricted')
                elif act == 'delete': AUTH.delete_user(uid)
                else: return s.send_json({'error': 'unknown action'}, 400)
                log('admin', u['id'], act, uid)
                return s.send_json({'ok': True})
        return s.send_json({'error': 'not found'}, 404)
    def do_GET(s):
        try: return s.route()
        except (BrokenPipeError, ConnectionResetError): pass
        except Exception as e:
            log('http error', s.path, e); traceback.print_exc()
            try: s.send_json({'error': str(e)}, 500)
            except Exception: pass
    def route(s):
        u = urllib.parse.urlparse(s.path); path = u.path; q = urllib.parse.parse_qs(u.query)
        if path == '/healthz':
            h = health(); return s.send_json(h, 503 if h['status'] == 'down' else 200)
        if path == '/login':
            if s.user(): return s.redirect(safe_next((q.get('next') or ['/'])[0]))
            return s.send_html(P.login_page(msg='You are signed out.' if q.get('out') else '', nxt=safe_next((q.get('next') or ['/'])[0])))
        if path == '/signup':
            if s.user(): return s.redirect('/')
            return s.send_html(P.signup_page())
        if path == '/logout': return s.redirect('/login')
        if path == '/forgot': return s.send_html(P.forgot_page(mail_ok=mailer.configured()))
        if path == '/reset':
            tok = (q.get('token') or [''])[0]; u = AUTH.check_reset(tok)
            if not u: return s.send_html(P.reset_invalid_page(), 400)
            return s.send_html(P.reset_page(tok, u['name']))
        if path in PUBLIC_FILES: return super().do_GET()
        u = s.user()
        if not u:
            if path.startswith('/api/'): return s.send_json({'error': 'sign in required'}, 401)
            return s.redirect('/login' + ('?next=' + urllib.parse.quote(s.path) if path != '/' else ''))
        if path == '/api/me': return s.send_json(A.public_user(u))
        if path in ('/admin', '/admin/'):
            if u['role'] != 'admin': return s.send_html(P.message_page('Admins only', 'This page is only for the site admin.'), 403)
            return s.send_html(P.admin_page(u))
        if path == '/api/admin/users':
            if u['role'] != 'admin': return s.send_json({'error': 'admin only'}, 403)
            return s.send_json({'me': u['id'], 'requireApproval': AUTH.setting('requireApproval', False),
                                'users': [A.public_user(x) for x in AUTH.users()], 'storage': AUTH.health()})
        if path == '/api/fleet':
            return s.send_json({'operators': fleet['operators'], 'tails': fleet['tails']})
        if path == '/api/state':
            with lock:
                planes = {p['tail']: public_plane(p) for p in state['planes'].values() if p.get('tail')}
                h = health()
            return s.send_json({'now': time.time(), 'pollSeconds': POLL_S, 'lastPoll': state['lastPoll'], 'lastSuccess': state.get('lastSuccess'),
                                'source': state['lastSource'], 'error': state['lastError'], 'health': h, 'planes': planes})
        if path == '/api/events' and q.get('recent'):
            n = max(1, min(int((q.get('recent') or ['24'])[0]), 200))
            with lock:
                evs = sorted(events, key=lambda e: e['ts'])
                lands = [e for e in evs if e['kind'] == 'landing'][-n:][::-1]
                out = []
                for e in lands:
                    # origin = this tail's latest takeoff before the landing (within 18 h) with no landing in between
                    org = None
                    for x in reversed(evs):
                        if x['hex'] != e['hex'] or x['ts'] >= e['ts']: continue
                        if e['ts'] - x['ts'] > 18 * 3600: break
                        if x['kind'] == 'landing': break
                        if x['kind'] == 'takeoff': org = x; break
                    out.append(dict(e, origin={'ap': org['ap'], 'ts': org['ts'], 'inferred': org['inferred'], 'how': org['how']} if org else None))
            return s.send_json({'events': out})
        if path == '/api/events':
            tail = (q.get('tail') or [''])[0].upper(); limit = min(int((q.get('limit') or ['50'])[0]), 5000)
            with lock: ev = [e for e in events if not tail or e.get('tail') == tail][-limit:]
            return s.send_json({'events': ev[::-1]})
        if path == '/api/report':
            try: return s.send_json(fleet_report((q.get('date') or [''])[0] or None))
            except ValueError: return s.send_json({'error': 'date must be YYYY-MM-DD'}, 400)
        if path == '/api/history':
            tail = (q.get('tail') or [''])[0].upper().strip(); days = max(1, min(int((q.get('days') or ['30'])[0]), RETAIN_DAYS))
            if not tail: return s.send_json({'error': 'tail required'}, 400)
            h = tail_history(tail, days)
            if (q.get('format') or [''])[0] == 'csv':
                b = history_csv(h).encode()
                s.send_response(200); s.send_header('Content-Type', 'text/csv; charset=utf-8')
                s.send_header('Content-Disposition', f'attachment; filename="{tail}-{days}d-history.csv"'); s.send_header('Content-Length', str(len(b)))
                s.end_headers(); s.wfile.write(b); return
            return s.send_json(h)
        if path == '/api/export':
            with lock: dump = {'format': 'jt1-history-v1', 'exported': time.time(), 'planes': {h: dict(p) for h, p in state['planes'].items()}, 'events': list(events)}
            return s.send_json(dump, extra={'Content-Disposition': 'attachment; filename="jet-tracker-1-history.json"'})
        return super().do_GET()

# ---------------------------------------------------------------- accounts
AUTH = A.Auth(os.path.join(DATA, 'runtime', 'auth.json'))
PUBLIC_FILES = {'/icon-192.png', '/icon-512.png', '/manifest.webmanifest', '/sw.js', '/favicon.ico', '/robots.txt'}
MAX_FORM = 16 * 1024

def public_base(h):
    b = (os.environ.get('PUBLIC_URL') or os.environ.get('RENDER_EXTERNAL_URL') or '').rstrip('/')
    return b or ('http://' + (h.headers.get('Host') or 'localhost'))

def safe_next(n):
    n = (n or '/').strip()
    if not n.startswith('/') or n.startswith('//') or '\\' in n or n.startswith('/login') or n.startswith('/signup') or n.startswith('/logout') or n.startswith('/reset') or n.startswith('/forgot'): return '/'
    return n[:500]

def keepalive():
    """Hit the public URL so Render's free instance does not idle out (skipped without RENDER_EXTERNAL_URL)."""
    base = (os.environ.get('RENDER_EXTERNAL_URL') or '').rstrip('/')
    if not base: return
    url = base + '/healthz'
    time.sleep(60)
    while True:
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'ParaFlightJetTracker1-keepalive/1.0'})
            with urllib.request.urlopen(req, timeout=30) as r: log('keepalive', r.status)
        except urllib.error.HTTPError as e: log('keepalive', e.code)
        except Exception as e: log('keepalive failed', e)
        time.sleep(600)

if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get('PORT', '8135'))
    seed_from_committed_state()
    store.start()
    AUTH.start()
    try: load_fleet()
    except Exception as e: log('fleet load failed', e)
    if purge:
        log('purging', len(purge), 'impossible events')
        with lock:
            for p in state['planes'].values():
                if any(x['hex'] == p.get('hex') for x in purge): recompute_last(p)
        store.save(deleted=list(purge), planes={x['hex']: dict(state['planes'][x['hex']]) for x in purge if x['hex'] in state['planes']})
    threading.Thread(target=poller, daemon=True).start()
    if os.environ.get('RENDER_EXTERNAL_URL'): threading.Thread(target=keepalive, daemon=True).start()
    log(f'ParaFlight Jet Tracker 1 on http://0.0.0.0:{port}  storage={list(store.status)}')
    ThreadingHTTPServer(('0.0.0.0', port), H).serve_forever()
