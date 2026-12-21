# Baby log

A small, local web UI for tracking a newborn: feeds (bottle or breast), sleeps,
nappies, weigh-ins and expressed milk. One Docker container (FastAPI + a static, no-build
frontend) reading and writing a DuckDB file that lives on the host in `./data/`.

## Run

```sh
make up        # build + start, waits until healthy  ->  http://localhost:8765
make logs
make down
make test      # API tests (uv + pytest, temp DuckDB file per test)
```

Open the app at its public address (or `http://localhost:8765` while testing) and add it to the
home screen. `make up PORT=9000` (or `BABY_PORT=9000`) changes the port; `BABY_DATA_DIR` moves
the data directory.

## Access and accounts

Everything needs a Google sign-in. Each baby has its own log, and only the members of that baby
can see or change it. Sign-up is open: any Google account with a verified email can sign in and
create its own baby. All `/api` routes except `/api/health` need a session cookie.

Every state-changing request (POST, PUT, PATCH, DELETE, including sign-out, invites and member
changes) must send an `Origin` header equal to the origin of `BABY_PUBLIC_URL`, or
`Sec-Fetch-Site: same-origin`. A request with neither is refused with 403. So `BABY_PUBLIC_URL`
must be set to the exact origin the browser uses. `GET /api/health` is not affected.

Secrets live only in a KeePassXC database. They are never written to `.env` or to the repo.
The only value in `.env` (git-ignored; copy from `.env.example`) is not secret:

| Variable | Meaning |
|---|---|
| `BABY_PUBLIC_URL` | the public origin, e.g. `https://baby.tmck.io`; used for the OAuth redirect and the CSRF origin check. It can also be set in the shell. |

`make up` starts the app locally without Google. Sign-in then returns 503 from `/auth/login`
because the client secret is missing. Use `make up-public` for real sign-in.

### Google OAuth client

1. In Google Cloud Console > APIs & Services > Credentials, create an **OAuth client ID** of
   type **Web application**.
2. Authorised JavaScript origin: `BABY_PUBLIC_URL`.
3. Authorised redirect URI: `{BABY_PUBLIC_URL}/auth/callback`.
4. Store the client ID and secret in KeePassXC (next section).

### Secrets in KeePassXC (one-time setup)

Needs `keepassxc-cli`. The database path is set only through the environment. It has no default.

```sh
export BABY_KEEPASS_DB=/path/to/vault.kdbx
keepassxc-cli add -p "$BABY_KEEPASS_DB" BABY_TRACKER_GOOGLE_CLIENT_ID
keepassxc-cli add -p "$BABY_KEEPASS_DB" BABY_TRACKER_GOOGLE_CLIENT_SECRET
keepassxc-cli add -p "$BABY_KEEPASS_DB" BABY_TRACKER_CLOUDFLARE_TUNNEL_TOKEN
```

Each `add -p` asks for the database password, then for the entry password.

Each value is stored in the entry's Password field.

| Entry (top level) | Password field holds | Exported as | Override variable |
|---|---|---|---|
| `BABY_TRACKER_GOOGLE_CLIENT_ID` | Google client ID | `GOOGLE_CLIENT_ID` | `BABY_KEEPASS_CLIENT_ID_ENTRY` |
| `BABY_TRACKER_GOOGLE_CLIENT_SECRET` | Google client secret | `GOOGLE_CLIENT_SECRET` | `BABY_KEEPASS_CLIENT_SECRET_ENTRY` |
| `BABY_TRACKER_CLOUDFLARE_TUNNEL_TOKEN` | Cloudflare Tunnel token | `TUNNEL_TOKEN` | `BABY_KEEPASS_TUNNEL_ENTRY` |

Other entry names can be set with the override variables in the table.

### Public access (Cloudflare Tunnel)

In the Cloudflare Zero Trust dashboard, create the tunnel, store its token in the
`BABY_TRACKER_CLOUDFLARE_TUNNEL_TOKEN` entry, and add a public hostname `baby.tmck.io` pointing to
`http://tracker:8000`. The same container serves the frontend and the API.

Then start the app and the tunnel:

```sh
export BABY_KEEPASS_DB=/path/to/vault.kdbx
make up-public
```

`make up-public` runs `./start-public.sh`. It asks once for the database password. It reads the
entries and gives the values only to the compose process. Compose runs with
`-f docker-compose.yml -f docker-compose.public.yml --profile tunnel up --build -d --wait`.
Inside the containers the secrets are files: `/run/secrets/google_client_secret` (the app reads
it through `GOOGLE_CLIENT_SECRET_FILE`) and `/run/secrets/tunnel_token` (cloudflared reads it
through `TUNNEL_TOKEN_FILE`, which needs cloudflared 2025.4.0 or newer).

For automated tests only, `BABY_KEEPASS_ALLOW_STDIN=1` lets the script read the password from
stdin instead of a terminal.

### After a reboot

**Verified.** The restart policy is `unless-stopped`. After `docker restart`, the secret file
`/run/secrets/google_client_secret` was still present. A container restart does not need the
KeePassXC password.

**Not tested.** A Docker daemon restart or a machine reboot. Expected (not verified): the
containers start again by themselves with the same secret, without the password. To apply new
secret values, run `make up-public` again.

**At rest.** With the Compose `environment:` secret source, the value is written into the
container's own filesystem layer. It is not a tmpfs and not in the project folder. It is stored
on disk under Docker's data root (usually `/var/lib/docker`, root-owned) while the container
exists. `make down` removes the container and that copy. The value is not visible in
`docker inspect` Env.

**Note.** `./update.sh --up` starts the stack without the tunnel profile and without secrets.
Use `make up-public` afterwards for public access.

### Sharing a log

**Settings > Members > Share this log** shows a QR code for `/join/<token>`. The link is valid
for 24 hours and works once. The person signs in with Google and joins that baby. There is one
role: every member can read, write, invite, remove another member and leave. The last member
cannot leave or be removed.

### Migration

Existing rows (from before accounts) are put under one baby named "Baby". The first sign-in by
an admin (see below) becomes its first member, if the baby has no members yet. Until then the data
is not visible to anyone.

### Admins

Admins are rows in the DuckDB table `admins` (emails are stored lower-case). Manage them with:

```sh
docker compose stop
make admin CMD=add EMAIL=you@example.com     # CMD is add, remove or list
docker compose up -d
```

This runs `python -m babytracker.admin <add|remove|list> <email>` in a container on the service
data volume. DuckDB allows one writer, so the command fails with an error while the server is
running. Stop the service first, run the command, then start it again.

## Using it

- **Start sleep / Start feed / Start expressing** begin a timed activity and switch the app to a
  fullscreen **stopwatch**: timer, Pause/Resume, Stop and Fix time. One of each
  can run at the same time (expressing during a feed or a sleep is fine). Paused time
  is excluded from the recorded duration everywhere. A breast feed asks which
  side first and has Left / Right lap buttons; the time on each side is stored
  with the feed and can be edited later. "Show dashboard" leaves the stopwatch
  (a compact running bar brings it back). Pause and side state live on the
  server, so a reload or a second phone shows the same thing. Stopping a feed
  offers the details (ml for a bottle, weight after for breast), skippable.
  A bottle feed can also record the **millilitres in the bottle** (when starting,
  stopping, adding or editing): "Millilitres taken" then starts at that amount
  when the feed stops, and the log shows "60 of 80 ml" when the two differ. Only
  the amount taken ever counts as intake.
  Stopping an express session asks for the ml expressed (also skippable; it can
  be filled in later from the log). A session that is still running is left out
  of the totals and charts until it is stopped.
- **Nappy / Weigh-in** log at the current time; the time can be changed.
  Express records ml expressed; it is never counted as intake. "Log a finished
  session instead" (or **Add an entry**) logs an express session after the fact.
- The forms ask for a **time of day only**. A new entry is put on the day being
  viewed; an edited entry keeps its own date. An end time earlier than the start
  means the next day (marked "+1 day"). The -5 min / +5 min chips carry the date
  across midnight, and **Now** sets today's date as well as the time; a small
  label beside the field names the date whenever it is not the day being
  viewed. An entry lasting a day or longer falls back to full date-and-time
  fields.
- Tap any row in the log (or a bar on the day strip) to edit or delete it.
  **Add an entry** logs something after the fact.
- Breast-feed intake is estimated as weight after minus weight before (1 g = 1 ml)
  when both weights are given. A finished breast feed without both weights is
  estimated from its length: active minutes (pauses excluded, at most 45) times
  the rate learned from weighed feeds. The rate is total ml over total active
  minutes of the 10 most recent weighed breast feeds that had ended when the
  feed started (ignoring ones with no gain, over 300 ml, or under 2 minutes),
  so weighing more feeds sharpens later estimates and never moves earlier ones.
  With fewer than 3 such feeds, or a feed of no length, it counts as a default
  **20 ml** (`BABY_BREAST_DEFAULT_ML`, 0-2000, sets this initial default; the
  Settings page can override it). No estimate is
  stored: estimates are worked out on read, so editing or deleting a weighed
  feed updates the feeds that came after it. All three are labelled as estimated
  wherever they are counted, and a running breast feed shows "about N ml so
  far" on the stopwatch once there is a rate.
- **Settings** (the cog) explains the breast feed estimate: what applies now
  with worked examples, the pooled sum behind the rate, every weighed feed with
  whether it is used or why not, and a form to change the default amount
  (0-300 ml) and to type in a rate (ml per minute, up to 20) that replaces the
  calculated one, also while there are too few weighed feeds. The 45 minute cap
  and the 1 ml floor still apply; weighed and bottle feeds are never affected.
  Each save is kept as a row with the moment it takes effect, and a feed uses
  the row in force when it started:
  - **Only feeds from now on** adds a row effective from now. Feeds that
    started earlier keep their figures (before the first row, the calculated
    rate and `BABY_BREAST_DEFAULT_ML`).
  - **Recalculate all feeds** replaces the whole history with one row
    effective from the beginning, so every unweighed breast feed is
    re-estimated.
  - **Reset to calculated** goes back to the calculated rate and the standard
    default: for all feeds it clears the history; for feeds from now on it
    adds a row with no overrides.
- **Over time** shows per-day sleep, intake, feeds, expressed ml, nappies and
  weight for the last 7/14/30 days or everything, plus a day-by-day sleep and
  feed pattern. Hover or focus a column for its readout; click it for a list of
  that day's entries (tap one to edit).
- **Zoom** on every graph (including the Today strip): pinch or ctrl+wheel to
  zoom, drag across a range to zoom to it (touch: long-press then drag, or the
  "Select range" toggle), shift+wheel or a one-finger sideways drag to pan,
  `+` / `-` / `0` on the keyboard, and Reset to go back.
- **Reminders** are things to do again and again, or once: "Vitamin D drops,
  daily", "Bath, every 2 days at 08:00", "Call the nurse, Thu 26 Nov 14:30".
  Add one from **Settings** (or the `+` on the Today card once there is one): a
  title, **Repeats** (Daily / Every 2 days / Weekly, or every N hours, days or
  weeks, optionally at a time of day) or **One time** (a date and a time), and
  optionally a description, one of 12 icons and one of 7 colours. Today lists
  them under the quick buttons, most pressing first: overdue (a filled row with
  a warning sign and "Overdue 2 h"), due ("Due now" / "Due today", heavy
  outline), coming up ("In 3 h · 20:00", "Tomorrow 8:00") and done ("Done
  8:12"). The round button ticks one off, also before it is due (the next due
  is then the occurrence after); the toast has Undo. Tap a row for its details,
  history, Pause and Delete. The Today button in the header counts what is due
  or overdue. A ticked one-time reminder stays on Today for the rest of that
  day, then moves to "Done" on Settings, where changing its date arms it again.
  **There are no notifications or sounds**: a page served over plain HTTP on
  the home network cannot send any, so a reminder is only seen when the app is
  open.
- **Weather** is shown for the home location chosen in **Settings > Weather
  location** (a search box fills a drop-down of matching places; no browser
  location prompt). The hourly forecast is kept for today and the next 5 days,
  and missing past hours are fetched from Open-Meteo's historical archive. When
  a day becomes yesterday, its forecast rows are replaced by what the weather
  actually was (retried sooner if the archive publishes them sooner). Hours the
  provider cannot supply are stored as `unavailable` and not fetched again.
  Today shows a weather card above Day at a glance with the selected day's hourly
  temperature, humidity and day/night shading (sunrise and sunset marked on the
  graph), plus a compact day picker for today and the next 5 days; hovering or
  tapping an hour updates the current temperature and humidity figures. **Over time** has a full-width hourly
  graph over the selected range. Weather needs outbound HTTPS access to
  `api.open-meteo.com`, `archive-api.open-meteo.com` and
  `geocoding-api.open-meteo.com`; no API key is required. Provider fetches are
  logged to stderr under `babytracker.weather` (`INFO` for forecast, archive
  and place-search fetches with date ranges and counts; `WARNING` with the
  exception when a fetch fails), visible in `make logs`.

## Data

`./data/baby.duckdb` (git-ignored). Timestamps are stored in UTC; the browser
shows local time and decides where each day starts and ends. DuckDB allows one
writer, so stop the container before opening the file read-write elsewhere:

```sh
make down && duckdb data/baby.duckdb 'select * from feeds order by started_at desc limit 10'
```

Back up by copying the file while the container is stopped.

Schema changes are applied at startup as additive, idempotent migrations
(`MIGRATION` in `babytracker/db.py`: new nullable/defaulted columns and new
tables only), so a newer build can be started on an older database file.

## Updating a deployed copy

The update bundle (`baby-tracker-update.zip`) contains code only, never `data/`. `update.sh`
(also `make update`) stops the containers, snapshots the database into `backups/`, and replaces
the code from the zip; `data/` and `backups/` are never touched.

```sh
make update ZIP=~/baby-tracker-update.zip UP=1   # UP=1 also rebuilds and starts
```

The first time, the checkout has no `update.sh` yet, so pull it out of the zip first:

```sh
unzip -o -j ~/baby-tracker-update.zip baby-tracker/update.sh -d .
bash update.sh ~/baby-tracker-update.zip --up
```

## API

| Method | Path | |
|---|---|---|
| GET | `/api/health` | liveness (no session needed) |
| GET | `/auth/login?invite=` | start Google sign-in (PKCE); `invite` carries a join token through sign-in |
| GET | `/auth/callback` | Google redirect target; sets the `baby_session` cookie |
| POST | `/auth/logout` | end the session |
| GET | `/api/me` | `{user, baby, babies}`: the signed-in user, the current baby (or null) and the babies they belong to |
| POST | `/api/babies` | `{"name"}`: create a baby, join it and make it current |
| PUT | `/api/session/baby` | `{"baby_id"}`: switch the current baby; 404 if not a member |
| POST | `/api/invites` | `{token, url, expires_at}`: a 24 hour, single-use invite to the current baby |
| GET | `/api/invites` | open invites for the current baby |
| DELETE | `/api/invites/{id}` | revoke an unused invite |
| GET | `/api/invites/{token}/preview` | `{baby_name, expires_at}`; 410 `invite_expired` / `invite_used`, 404 unknown |
| POST | `/api/invites/{token}/accept` | join that baby and make it current |
| GET | `/api/invites/{token}/qr.svg` | QR code of the join link (current baby's invites only) |
| GET | `/api/members` | members of the current baby |
| DELETE | `/api/members/{user_id}` | remove a member; 409 `last_member` |
| POST | `/api/members/leave` | leave the current baby; 409 `last_member` |
| GET | `/join/{token}` | the app page for accepting an invite |
| GET | `/api/status` | in-progress sleep/feed/express (`active`) and the latest entry of each type (`last.breast` = latest finished breast feed) |
| GET | `/api/breast-rate?at=&exclude_id=` | the rate an unweighed breast feed starting at `at` would be estimated from (`ml_per_min`/`feeds` null when too few weighed feeds; `feeds` alone null when the rate was set in Settings), plus `max_seconds`, `min_ml`, `default_ml`; `exclude_id` leaves out the feed being edited |
| GET | `/api/settings/breast-estimate` | the Settings page: saved rows (`history`, newest first; `current` = the one in force now), `in_force` (source, rate, default, worked examples), the pooled sum (`pool`), the rule constants (`rule`), input `limits`, and every weighed breast feed (`weighed`, newest first) with `used` or the `reason` it is not |
| PUT | `/api/settings/breast-estimate` | `{"default_ml": 0-300\|null, "manual_rate_ml_per_min": >0-20\|null, "scope": "all"\|"future"}` (null = no override). `all` replaces the history with one row from the beginning; `future` adds a row effective from now. 422 on bad values. Returns the same body as GET |
| DELETE | `/api/settings/breast-estimate` | reset: clears the saved rows, so every feed is back on the calculated rate and `BABY_BREAST_DEFAULT_ML`. Returns the same body as GET |
| GET | `/api/settings/weight-target` | the target weight gain periods (`targets`, ordered by week), the `anchor` the target line starts from (the earliest weigh-in, `{at, grams}`, or null), and input `limits` |
| PUT | `/api/settings/weight-target` | `{"targets": [{"start_week", "end_week", "grams_per_week"}, ...]}`: 1-10 whole-number periods, weeks counted from the first weigh-in. The first starts at week 0, each next one starts where the previous ended, `end_week` ≤ 104, `grams_per_week` 1-1000. Replaces the saved periods. 422 on bad values. Returns the same body as GET |
| DELETE | `/api/settings/weight-target` | clears the target, so the weight chart shows no target line. Returns the same body as GET |
| GET | `/api/weather/locations?q=` | weather location drop-down choices: curated cities for an empty `q`, otherwise Open-Meteo geocoding matches (`place_id`, `name`, `admin1`, `country`, `country_code`, `latitude`, `longitude`, `timezone`). 503 if place search is unavailable |
| GET | `/api/settings/weather-location` | `{location}`: the home location chosen for weather, or null |
| PUT | `/api/settings/weather-location` | `{place_id?, name, admin1?, country?, country_code?, latitude, longitude, timezone}`: save the home location; moving it clears that baby's cached weather. 422 on bad values. Returns `{location}` |
| DELETE | `/api/settings/weather-location` | clears the home location and cached weather. Returns `{location: null}` |
| GET | `/api/weather?start=&end=` | hourly weather for the home location over `[start, end)`: `{location, start, end, hours: [{time, temperature_c, humidity_pct, is_day, source}], days: [{date, sunrise, sunset, source}], error}`. `source` is `actual`, `forecast` or `unavailable`; `error` is true when a provider request failed (cached rows are still returned) |
| GET | `/api/events?start=&end=` | everything overlapping the window (ISO timestamps with offset) |
| GET | `/api/summary?start=&end=` | totals for the window |
| GET | `/api/daily?tz=&end=&start=` | totals per local calendar day (`tz` is an IANA zone; no `start` = since the first entry) |
| POST | `/api/sleeps`, `/api/feeds` | no `started_at` = now; no `ended_at` = in progress (409 if one already is). A bottle feed may carry `bottle_ml` (0-2000): what was in the bottle |
| POST | `/api/sleeps/{id}/stop`, `/api/feeds/{id}/stop` | end now, or at `ended_at`; feeds also accept `amount_ml`, `bottle_ml`, `weight_before_g`, `weight_after_g` (each only written when given) |
| POST | `/api/expresses` | no `started_at` (or `logged_at`) = now. No `amount_ml` = a running timer (409 if one already is; independent of sleeps and feeds). `amount_ml` (1-2000) alone = a session logged at that one moment; with `ended_at` = a finished, timed session (`ended_at` without `amount_ml` is a 422) |
| POST | `/api/expresses/{id}/stop` | end now, or at `ended_at`; optional `amount_ml` (it can be added later with PUT) |
| POST | `/api/sleeps/{id}/pause`, `/resume` (same for feeds and expresses) | pause / resume the running timer; 409 if already paused / not paused / stopped. Stopping while paused ends at the pause moment |
| POST | `/api/feeds/{id}/side` | `{"side": "left"\|"right"}` moves a running breast feed's clock to that side (same side = no-op); 409 for bottle feeds |
| POST | `/api/nappies`, `/api/weights` | no `logged_at` = now |
| PUT | `/api/{sleeps,feeds,nappies,weights,expresses}/{id}` | replace an entry |
| DELETE | `/api/{sleeps,feeds,nappies,weights,expresses}/{id}` | |
| GET | `/api/reminders` | every reminder, most pressing first, each with its `state` (`overdue`, `due`, `upcoming`, `done`, `paused`), `next_due_at`, `overdue_at`, `all_day`, `finished`, `last_completed_at` and `last_completion_id` |
| POST | `/api/reminders` | `{"title", "description"?, "unit": "hours"\|"days"\|"weeks"\|"once", "every"? (1-72 h, 1-365 d, 1-52 w), "at"?: "HH:MM", "on"?: "YYYY-MM-DD", "tz": IANA zone, "icon"?, "colour"?}`. `once` needs `on` and `at`; `at` is ignored for hours. 201 |
| PUT | `/api/reminders/{id}` | replace a reminder; changing `every`, `unit`, `at`, `on` or `tz` starts its schedule again from now (its history is kept) |
| POST | `/api/reminders/{id}/pause`, `/resume` | 409 if already paused / not paused; resuming starts the schedule again from now |
| POST | `/api/reminders/{id}/complete` | tick it off now, or at `completed_at`; returns `{reminder, completion}`. 409 while paused or already done |
| GET | `/api/reminders/{id}/completions?limit=` | its ticks, newest first (default 20, max 100) |
| DELETE | `/api/reminders/{id}/completions/{completion_id}` | undo a tick; returns the reminder |
| DELETE | `/api/reminders/{id}` | the reminder and its ticks |

Sleeps and feeds carry `paused_seconds`, `paused_at` (set while paused) and
`duration_seconds` (wall time minus pauses; null while running). Feeds also
carry `left_seconds`, `right_seconds`, `active_side`, `side_since` and
`intake_source` (`measured`, `weights`, `rate`, `manual_rate` or `default`). A
`rate` or `manual_rate` feed, and a running breast feed that will become one,
also carries `intake_rate_ml_per_min`, `intake_rate_feeds` (weighed feeds
behind the rate; null for a rate set in Settings) and
`intake_rate_max_seconds` (the cap on counted time); they are null
otherwise. A new breast feed takes
`side` to start timing on it.

A bottle feed has two amounts: `amount_ml` is what the baby took, `bottle_ml`
(optional, 0-2000, null when not recorded) is what was in the bottle. Only
`amount_ml` is intake: `intake_ml`, the summaries and the daily totals never
read `bottle_ml`, also for a feed that has no `amount_ml` (yet). The server
does not compare the two (a top-up can make taken the larger). `bottle_ml` is
ignored (stored as null) on a breast feed, on create, edit and stop alike. On
PUT, leaving the key out keeps the stored value, so a page loaded before the
field existed cannot wipe it; an explicit `null` clears it. The column is
added to an existing database at startup; old feeds read back null.

Reminders (`babytracker/reminders.py` has the rules): a day or week cadence is a
grid of occurrences in the reminder's own time zone (`tz`, sent by the browser
that saved it), starting on the day it was created or last rescheduled. With a
time it is due then and overdue an hour later; without one it is due all that
local day and overdue once the day is over. A tick counts for the latest
occurrence that has started and is not ticked, else for the next one coming,
so a late tick leaves no backlog and an early tick moves the next due to the
occurrence after. An hours cadence is due N hours after the last tick. A
`once` reminder is due at its date and time, stays overdue until ticked, and
is finished by one tick (`finished`, no `next_due_at`). Icons: `bell`, `clock`,
`droplet`, `bath`, `pill`, `thermometer`, `scissors`, `sun`, `moon`,
`calendar`, `heart`, `star`. Colours: `neutral`, `orange`, `yellow`, `green`,
`blue`, `purple`, `pink`.

Expresses carry the same timer fields (`started_at`, `ended_at`,
`paused_seconds`, `paused_at`, `duration_seconds`) plus `logged_at` (always
equal to `started_at`) and `amount_ml` (null while running, and for a stopped
session whose amount has not been given yet). A session logged at one moment,
which is every express from before they could be timed, reads as
`started_at` = `ended_at` = `logged_at` with a duration of 0. The columns are
added to an existing database at startup; old rows are not rewritten.
Summaries add `express_ml` / `express_count`, counting finished sessions only
(by the day they started).

Interactive docs are off in the shipped app (the pages load scripts from a third-party
CDN on the app's own origin). Enable them for a local instance with `BABY_DOCS=1`, then
open `http://localhost:8765/docs`.

### Hard limits

One self-registered account must not be able to exhaust the shared, single-writer service. The
store enforces per-baby caps (50,000 rows per entry table, 200 reminders, 200 saved breast-estimate
rows, 20 open invites) and 50 babies per user; requests over them get `429`. Request bodies are
capped at 64 KiB and rejected before they are buffered or parsed. Pending sign-ins (1,000 at once)
and expired or used invites are purged automatically, and a removed member's invites are revoked so
they cannot rejoin.
