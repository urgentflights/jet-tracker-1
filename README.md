# ParaFlight Jet Tracker 1

Live map + cards for the Part 135 fleets you work with, grouped and colour-coded by operator.

## Layout
- `server.py` – stdlib Python backend. Every 30 s it makes one batched request for all tails (by ICAO hex) to
  `api.adsb.lol` with automatic failover to `opendata.adsb.fi` (a failing source is backed off 30 s → 10 min; a
  chunk that fails on one source is retried on the other). It keeps the latest + last-known position of each
  plane, **detects takeoffs and landings**, matches each to the nearest airport (`data/airports.json`, OurAirports)
  and serves `public/` plus the API below. The poller never dies: every error is caught and shown in `/healthz`.
- `store.py` – history persistence (events + last-seen state). See *History storage*.
- `tools/history.py` – JSON export/import of the history (to move databases).
- `public/` – front end (MapLibre + OpenFreeMap tiles, PWA). Map view with an **Active now** panel (sortable,
  tap a row to fly to the plane) and an **All tails** card list; **Table** view with every tail, search,
  operator/type/status filters and sortable columns (tail, operator, type, status, last landed, last seen).
  Header badge "Data X sec old · source" turns amber after 90 s and red after 5 min. Times are shown in the
  viewer's local zone with a zone label.
  **Report** view: daily fleet report (pick a date; default yesterday, America/New_York) – per operator and tail,
  every leg (from, to, takeoff, landing, block estimate = airborne + 12 min taxi), totals per tail/operator and
  lifeguard flags. **Availability** view: tails on the ground, longest-on-ground first, with operator/type
  filters and the tails never seen since tracking began. Tap any tail (lists, report, popup) for its
  **30-day history** panel: legs, route lines on the map for ticked legs, totals and a CSV download.
- `data/fleet.json` – **the fleet list. Edit this to add operators/tails.**
- `data/state.json` – committed seed of last-known positions (read at startup, never written by the server).

## Accounts (sign-in required)
Everything except `/healthz`, `/login`, `/signup` and the app icons needs a signed-in, active account
(`auth.py`, pages in `auth_pages.py`). Logged-out API calls get HTTP 401; pages redirect to `/login`.
- Anyone can create an account at `/signup` (name, email, password ≥ 8 chars). Accounts are active at once unless
  the admin turns on **New signups need approval** on `/admin`; then they wait as *pending* until approved.
- Admin: `ADMIN_EMAIL` (default sim@paraflight.aero). That email can only sign up with the `ADMIN_SETUP_CODE` env
  var (link "Setting up the site admin account?" on the sign-up page); the account gets role admin.
  `/admin` lists users (name, email, signed up, last sign-in, status) with Approve / Restrict / Restore / Delete.
  Restrict and Delete sign the person out everywhere. The admin can't restrict or delete their own account.
- Passwords: scrypt (n=2^14, r=8, p=1) + per-user salt. Sessions: random token in an HttpOnly, Secure,
  SameSite=Lax cookie signed with `SESSION_SECRET` (only its SHA-256 is stored); 30 days with "keep me signed
  in", else 12 h. POSTs must be same-origin (Origin/Referer check). Sign-in is limited to 10 tries per email and
  20 per IP per 15 min; sign-up to 10 per IP per hour.
- **Forgot password:** `/login` → *Forgot password?* → `/forgot` (always the same "if an account exists…"
  reply; 5 requests per IP per 15 min, 3 emails per address per hour). Links are `/reset?token=…`: random,
  single-use, 1 hour, only the SHA-256 is stored (kind `reset` in the auth stores); a newer link cancels older ones.
  Resetting signs the person out everywhere; active users are then signed in, pending users stay pending,
  restricted or deleted users can't use links (restricting cancels them). On `/admin` every non-restricted
  user has a **Reset link** button that makes a one-time link for the admin to send himself.
- **Email (optional, `mailer.py`):** set ONE of `RESEND_API_KEY`, `BREVO_API_KEY`, `SENDGRID_API_KEY` plus
  `MAIL_FROM` (e.g. `ParaFlight Jet Tracker <no-reply@paraflight.aero>`), or `SMTP_HOST`/`SMTP_PORT`/
  `SMTP_USER`/`SMTP_PASS`/`SMTP_FROM`. Render free web services block outbound SMTP ports 25/465/587, so use an
  HTTPS API (or an SMTP relay on port 2525). Set `PUBLIC_URL` if the site moves off its Render URL. With no mail
  configured, the forgot page tells people to ask the site admin for a reset link. `/healthz` shows `mail`.
- `POST /api/account/delete` `{"password": ...}` – a signed-in user deletes their own account (not the admin).
- Storage: table `jt_auth` in Postgres + hashes `jt:auth:*` in Key Value + `data/runtime/auth.json`; newest
  record wins, deletions are kept as tombstones.
- The service worker never caches pages, `/api/*` or auth pages; signing out also clears the browser cache.

## API
- `/api/me` – the signed-in user
- `/api/fleet`, `/api/state` (planes keyed by tail, incl. `lastLanding`, `lastTakeoff`, `phase`, `health`)
- `/api/events?tail=N123AB&limit=50` – newest takeoff/landing events
- `/api/events?recent=24` – the newest landings across the fleet (with matched origin)
- `/api/report?date=YYYY-MM-DD` – daily fleet report (default yesterday in America/New_York)
- `/api/history?tail=N123AB&days=30` – legs for one tail (`&format=csv` downloads a CSV). A landing whose takeoff
  wasn't heard gets its origin from the previous landing airport (`fromPrior: true`, "prior stop").
- `/api/export` – full history dump (JSON)
- `/healthz` – JSON: `status` ok / stale / down / starting, seconds since last successful poll, source health,
  storage health. HTTP 503 only when no poll has succeeded for 10 min.

## Takeoff / landing detection
- **Seen on ADS-B**: the transponder's on-ground flag (or < 35 kt within 2.5 nm of an airport) flips → takeoff
  or landing at the nearest airport within 5 nm.
- **Inferred** (marked "inferred" in the UI): an airborne plane last heard below 3,500 ft within 10 nm of a
  medium/large airport (else 5 nm of any airport) and then silent for 10 min is logged as landed there (it is
  withdrawn if the plane is heard airborne again within 25 min). A plane that was lost at altitude and is next
  heard on the ground gets a landing at that airport; a plane next heard already airborne gets an inferred takeoff
  from where it was last parked ("~" before the airborne time).
- Coverage gaps mean some small-field landings are missed or timed late; tails never heard since tracking started
  show "never seen yet".

## Lifeguard / medevac highlighting
An aircraft is flagged `lifeguard: true` (with `lifeguardReason`) in `/api/state` when, on the current ADS-B record:
1. the transponder's emergency/priority status is `lifeguard` (readsb `emergency` field from adsb.fi / adsb.lol), or
2. the callsign (trimmed, upper-case) starts with `LIFEGUARD` or `LIFEGRD`, or
3. the callsign is exactly its own registered tail with an "L" lifeguard marker: tail + `L` (N123AB → N123ABL, only if
   the tail doesn't already end in L) or `L` + tail without the N (N123AB → L123AB).
Nothing looser is used (no "contains L", no operator ICAO prefixes) to avoid false positives. Once seen during a flight
the flag sticks until landing, and that flight's takeoff/landing events carry `lifeguard: true`. Most medevac crews
never set the status, so some lifeguard flights won't be flagged. UI: operator name in bold red (Active now, Recently
landed, map popup) and a red map marker/trail, with a "Red = Lifeguard/medevac" legend on the map.

## History storage
All configured backends are written in parallel by a background thread; if one is down the app keeps running from
memory and retries with backoff, then merges and re-syncs when it is back.
- `DATABASE_URL` – Postgres (driver `pg8000`, in `requirements.txt`). Tables `jt_events`, `jt_planes` are created
  automatically. Render free Postgres `jet-tracker-1-db` (dpg-dc0amvetlv9c739mh4u0-a, Virginia) **expires
  2026-12-20** (Render free databases last 30 days) – before then export and move it (below).
- `KV_URL` – Render Key Value `jet-tracker-1-kv` (red-dc0anb6tlv9c739mifvg, free, internal URL
  `redis://red-dc0anb6tlv9c739mifvg:6379`). Survives web-service redeploys/restarts; free Key Value keeps data in
  memory only, so it can be lost if Render restarts the Key Value instance itself.
- Retention: events older than `RETAIN_DAYS` (default 90) are pruned hourly from memory and all backends.
- `render.yaml` (Blueprint `exs-dc1r71qjnfac739i0c90`, auto-sync off) wires `DATABASE_URL` from `jet-tracker-1-db`
  via `fromDatabase` once the Blueprint sync is approved in Render.
- `data/runtime/history.json` – always written (durable on a normal machine, wiped on Render redeploys).

### Moving the history (e.g. to Supabase before the free Postgres expires)
    python3 tools/history.py export --url https://jet-tracker-1.onrender.com > history.json
    python3 tools/history.py import history.json --db "postgresql://USER:PASS@HOST:5432/postgres?sslmode=require"
Then set the service's `DATABASE_URL` to the new database and redeploy. On startup the app also merges whatever
it finds in Key Value into a new, empty database automatically.

## Adding a tail / operator
Add to `operators`: `{"id":"newop","name":"New Op","base":"TEB","color":"#ff8800"}`
Add to `tails`:     `{"tail":"N123AB","op":"newop","model":"Citation XLS"}`
`hex` is optional – the server looks the Mode S hex up on registry.faa.gov automatically within a minute
(file is re-read whenever it changes; no restart needed).

## Run
    ./run.sh            # http://localhost:8135   (POLL_SECONDS=30, PORT=8135 env vars)

## Hosting
APIs send no CORS headers, so a small backend is required (no pure-static hosting).
Any host that can run `python3 server.py` works (Render, Fly.io, Railway, a VPS, a home PC).
From a normal machine `./tunnel.sh` gives a free trycloudflare.com URL with no account (URL changes each restart).

## Deployed on Render (free plan)
Public repo `urgentflights/jet-tracker-1` (service srv-dbsf9961egvs73dmaqhg). If a push does not deploy, trigger one from the Render dashboard/API.
To add an operator/tail: edit `data/fleet.json` on GitHub (pencil icon) and commit – Render redeploys in ~2 min.
Free plan: would sleep after ~15 min without visitors, so the server pings its own `/healthz` every 10 min
(`RENDER_EXTERNAL_URL`). The disk is ephemeral; history lives in Postgres / Key Value (see above).
