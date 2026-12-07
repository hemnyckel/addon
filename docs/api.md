# Relay API — Hemnyckel

The relay runs as a Home Assistant add-on inside the home. The iOS app talks to
it over HTTPS (on the LAN, or through a VPN / Home Assistant Cloud when away).
There are **no accounts** — pairing is a one-time code, and every device gets its
own bearer token.

Base URL: `https://<relay-host>/api`

## Pairing

The relay shows a short-lived pairing code (in the add-on log / a Home Assistant
notification). The app scans a QR code or types the code.

```
POST /pair            { "code": "123456", "name": "Claes' iPhone" }
  -> 200 { "device_token": "<opaque>", "relay_id": "<uuid>" }
  -> 401 invalid or expired code
```

Codes are single-use and expire after a few minutes.

## Registration & preferences

```
POST /register        Authorization: Bearer <device_token>
  { "apns_token": "<hex>", "person": "claes", "apns_env": "development", "prefs": {...} }
  -> 200 { "ok": true }
```

`apns_token` is the Apple device token. `person` links the device to a family
member so notifications can be targeted. `apns_env` is `development` (Xcode debug
builds, APNs sandbox) or `production` (TestFlight / App Store); the relay stores
it per device and sends to the matching APNs host. `prefs` is a small object (see
below).

`apns_token` may be **empty** — a device without push (a simulator, or before an
APNs key exists) should still register, so the relay learns its `person` and can
attribute an app-initiated lock/unlock to them.

## Events

```
GET /events?since=<epoch>&before=<epoch>&door=<id>&person=<id>&limit=<n>
  -> 200 { "events": [Event, ...] }      # the newest <limit>, oldest first
GET /ws                                  # live Event stream (WebSocket)
```

Apps and widgets read history from here. The relay also keeps a bounded local
cache, so the app still shows the last events when Home Assistant is briefly
unavailable.

The window is taken from the **newest** end: when the journal holds more events
than `limit`, the newest are returned and the oldest are dropped, so the latest
event is always included however long the journal has grown. The result is
sorted oldest first for display. `since` is inclusive (`ts >= since`); `before`
is the cursor for paging older history (`ts < before`). The default `limit` is
`2000`, the journal's own retention bound, so one call without a limit returns
everything the relay keeps.

## State

```
GET /state
  -> 200 {
      "doors": [ { "id":"front","name":"...","locked":true,"open":false,
                   "battery":92,"last_event":Event } ],
      "presence": {
        "claes": { "state":"home", "source":"wifi", "at":1758...,
                   "evidence":"router", "last_home":1758..., "stale":false },
        "anna":  { "state":"away", "source":"geofence", "at":1758...,
                   "last_home":1758..., "stale":false }
      },
      "role": "owner", "device_id": "...", "expires": null,
      "last_event_at": 1758...,
      "relay": { "online": true, "apns": true }
    }
```

`presence` is per **person** and comes from that person's phone geofence and
from the home network, each with a shelf life (see [Presence](#presence)).
`state` is the effective state now; `source` is `wifi` (the house saw the phone),
`geofence` (the phone's own report) or `lock` (a brief hint); `evidence` says
what saw it on the network (`router` or `wifi`) and only rides along on a
`wifi` entry; `at` is when it was last confirmed; `last_home` is the last
confirmed home (so a lapsed one can read "senast hemma 09:17"); and `stale` marks
a `home` whose confirmation has run out. It is empty for a guest. `last_event_at` is the journal's **ingest** truth
— the newest event's timestamp, `null` on an empty journal — the same pulse
`/health` reports, so the app can tell "no events" from "the read path is
behind".

## Actions

```
POST /action          Authorization: Bearer <device_token>
  { "door": "front", "action": "lock" | "unlock" }
  -> 200 { "ok": true, "confirmed": true }
  -> 409 { "ok": false, "detail": "the lock did not confirm" }
```

Actions are forwarded to Home Assistant. If the lock does not confirm, the app
shows a clear, recoverable state — never a silent success.

When the lock reports the operation back, the relay **credits it to the person**
whose device asked for it: the event becomes `source: "app"`, `method: "App"` and
that person, so history reads "Claes · App" instead of "Oattribuerad" (and the
"never notify the person who acted" rule works for app actions too). The credit
is short-lived and only ever applies to a report that carries no attribution of
its own — a keypad or fingerprint entry is never overwritten.

## Garage doors

Från relä 0.10.44 har ägare alltid tillgång. Övriga får porten först när
ägaren tilldelar den via `PUT /api/people/<person-id>/garage/<door-id>` med
`{"allowed": true}` eller återkallar med `false`. Ägarens `GET /api/people` visar
varje persons tilldelade portar i `garage_doors`. Tilldelningen följer personen
vid parkoppling och namnbyte. Koppla fler telefoner till en befintlig person
genom att ange personens namn i familjeinbjudan.

Utan tilldelning visas inte porten i tillstånd eller historik, och styrning och
kamera nekas. Gästens tilldelning är appåtkomst, omfattas av gästens schema och
slutdatum och skriver ingen kod till ett fysiskt lås.

Från relä 0.10.45 journalför det trådlösa kontaktparet både start
(`garage_opening`/`garage_closing`, `door_open: null`) och bekräftat ändläge
(`unlock`/`lock`). Garagehändelser har `kind: "garage"`. Utan ett matchande
appkommando får händelsen `source: "garage_local"` och inget personnamn.
Kontakterna visar riktningen från ett ändläge; de kan inte skilja en fysisk
knapp från en fjärrkontroll eller avgöra rörelser som sker helt mellan givarna.

Från relä 0.10.46 kontrolleras kontaktparet var 15:e sekund. Ägaren får en
notis om en eller båda givarna är otillgängliga i två minuter, om båda visar
sitt ändläge i 30 sekunder eller om en påbörjad körning inte får ett ändläge
inom 45 sekunder medan givarna är nåbara. Ett bekräftat appstopp avbryter
körtidsbevakningen. Ett sammanhängande fel ger en notis och efter 30 sekunder
med trovärdigt läge ett tyst återställningsbesked. En körning som redan larmat
kräver ett bekräftat ändläge. En aktiv felavisering överlever omstart.

A motorised garage door is not a lock: it is open, closed, or somewhere between
the two, and it is driven by impulses rather than by a lock/unlock command. Such
a door is configured with `kind: "garage"` instead of `lock_entity`, and the
relay presses the ESPHome device's buttons — which own the interlocks, so a
pulse can never be sent in a state where it would do the opposite of what was
asked.

```
{ "id": "garage", "name": "Garageport", "kind": "garage",
  "closed_sensor": "binary_sensor.garageport_givare_stangd_binar",
  "open_sensor":   "binary_sensor.garageport_givare_oppen_binar",
  "moving_sensor": "binary_sensor.garageport_i_rorelse",
  "open_button":   "button.garageport_oppna",
  "close_button":  "button.garageport_stang",
  "stop_button":   "button.garageport_stopp",
  "pulse_button":  "button.garageport_puls" }
```

`GET /state` reports it as:

```
{ "id": "garage", "name": "Garageport", "kind": "garage",
  "locked": null, "open": true | false | null, "moving": true | false | null }
```

`open` is `true` only when the open sensor says so and `false` only when the
closed one does; anything else is **unknown**, never "closed" by default.

`tracking` says whether the relay can tell where the door is at all — true only
when **both** end sensors are configured. A door can be wired without them while
they are still being mounted: give it `moving_sensor` and `pulse_button` only,
and the app offers a single *Activate* action instead of guessing a position.
The open-too-long reminder needs the sensors and stays quiet until they exist.

#### Optional wireless end positions for display

To try two IKEA MYGGBETT contacts (Matter over Thread), add their actual Home
Assistant binary-sensor IDs to the existing garage entry under `doors`:

```yaml
closed_contact: binary_sensor.garageport_myggbett_stangd
open_contact: binary_sensor.garageport_myggbett_oppen
```

Mount `closed_contact` so its magnet is next to it only when the door is fully
closed, and `open_contact` so its magnet is next to it only when the door is
fully open. The raw Home Assistant contact state is `off` when the magnet is
present and `on` when it is away. No template or inversion in Home Assistant
is needed for these two options.

`GET /state` reports the result separately as `garage_position`:

| `closed_contact` | `open_contact` | `garage_position` |
|---|---|---|
| `off` | `on` | `closed` |
| `on` | `off` | `open` |
| `on` | `on` | `between` |
| `off` | `off` | `conflict` |
| Either missing, unknown or unavailable | | `unknown` |

These contacts supply the displayed position, end-of-travel events and
open-too-long reminders. A short change that disappears before the position
settles does not generate an arrival event. The local `closed_sensor` and
`open_sensor` still supply the original `open` and `tracking` fields.

`contact_control: true` opts in to directional commands using the same guarded
`pulse_button`. `open` requires a confirmed closed position and `close` a
confirmed open position, with the ESPHome `moving_sensor` reporting idle.
`garage_contact_control` tells the app whether to use these checks and
`garage_can_stop` tells it whether a stop button is configured.

`open_alert_motion` accepts a comma-separated list of Home Assistant binary
sensors for motion or presence inside the garage. All must report `off` for the
quiet window. The optional `open_alert_camera_fps` lists numeric camera health
sensors: a camera reporting zero or unavailable restarts the quiet window
when it recovers. No alert or camera signal issues a motor command.

Four actions, each one button press:

```
POST /action  { "door": "garage", "action": "open" | "close" | "stop" | "pulse" }
  -> 200 { "ok": true, "confirmed": true | false | null }
  -> 200 { "ok": false, "detail": "already open" | "already closed"
                                    | "not moving" | "not between" }
```

- `open` / `close` — refused with a reason when the door is already there.
- `stop` — only while it is travelling.
- `pulse` — only when it stands between the sensors; one impulse sends it on.
- `confirmed` means *the door left the position it was in* (or, for `stop`, that
  it is no longer moving). It never means "the door has arrived"; a full travel
  takes tens of seconds. `null` means there were no usable end sensors to tell.

`open` is treated exactly like `unlock` for attribution: the end-of-travel event
that follows is credited to the person whose device pressed, and the notification
reads "Öppnades" rather than "Låstes upp". A garage door has no Live Activity —
the card shows a lock, which would be a lie about a port. Events use the shared
vocabulary: **`unlock` = the door opened, `lock` = it closed**, and only the
positive edge becomes an event (arriving at an end position — the other edge is
the same journey from the other side).

### A door left open

A garage door that stands open is the one event nobody reports: the lock is not
involved, and no one pressed anything. The relay keeps the clock itself and
sends **one** reminder per opening once the limit has passed
(`open_alert_minutes`, 10 by default; `0` turns it off; a door can set its own).
The reminder is a question, not an alarm — quiet hours are deliberately bypassed,
because an open port at 03:00 is exactly what you want to know about.

```json
{ "aps": { "alert": { "title": "Garageport",
                      "subtitle": "Öppen i 12 min",
                      "body": "Ska den vara öppen? Öppna appen för att se garaget." },
           "mutable-content": 1, "category": "DOOR_EVENT",
           "interruption-level": "time-sensitive" },
  "door": "garage",
  "snapshot": "/api/snapshot/garage" }
```

APNs cannot carry an image, so `snapshot` is a **relative** path: the app's
notification extension prefixes it with the relay it is paired to and fetches it
with its own device token. The relay therefore never has to know its own public
address, and the picture is what the camera sees *when the notification arrives*.

```
GET /snapshot/<door>        Authorization: Bearer <device_token>
  -> 200 image/jpeg         # Home Assistant's camera proxy, one still
  -> 404 no camera for this door
  -> 502 the camera did not answer
```

A guest may only fetch snapshots for their own doors. Set `snapshot_entity` on
the door (a `camera.*` entity) to enable it; without one the reminder is sent
without a `snapshot` key.

### The camera, live

The garage sheet can show the camera as a stream instead of a still. Home
Assistant's `camera/stream` is websocket-only, so the relay asks for it and hands
the app a path that AVPlayer can play:

```
GET /camera/<door>/stream?token=<device_token>
  -> 200 { "path": "/api/camera/garage/hls/<ha-token>/master_playlist.m3u8",
           "source": "homeassistant" }
  -> 404 no camera for this door
  -> 502 the camera has no stream

GET /camera/<door>/hls/<path>?token=<device_token>
  -> 200 the playlist or segment, proxied from Home Assistant
```

The proxy mirrors Home Assistant's own HLS paths, so the relative URIs inside a
playlist keep working; every URI is given `?token=` on the way through, because
AVPlayer fetches playlists and segments itself and sends no headers. The player's
own `_HLS_*` query (`_HLS_msn`, `_HLS_part`) is handed on unchanged — low-latency
HLS asks for a blocking playlist reload, and a proxy that swallows it leaves the
player on its last frame. Guests may only stream their own doors. The still
(`/snapshot/<door>`) remains the fallback when a camera cannot stream.

Starting a stream in Home Assistant takes several seconds, and the sheet is
opened twice in a row — look, press, look again. So after the last request the
relay keeps the session alive for five minutes (`WARM_SECONDS` in `app/warm.py`)
by polling the variant playlist and the newest part every half second. The playlist alone
is not enough: Home Assistant stops producing when nobody asks for the pictures
and drops the session within about twenty seconds. Measured against a live
camera: a cold open took 8.7 s, a re-open after 45 s or 75 s took 0.3–0.9 s and
returned the same session.

## Live Activities

While a door is unlocked, the relay keeps a Live Activity (Lock Screen +
Dynamic Island) in step with it. All three calls are authenticated with the
device token:

```
POST /live/start-token   { "apns_token": "<hex>", "kind": "door" | "energy" }
  -> 200 { "ok": true }        # the ActivityKit push-to-start token

POST /live/activity      { "apns_token": "<hex>", "door": "front", "kind": "door" }
  -> 200 { "ok": true }        # a running activity's per-activity token
  -> 400 unknown door

DELETE /live/activity?door=front&kind=door
  -> 200 { "ok": true }        # the app ended the activity
```

The relay owns the start/update/end pushes itself (topic
`<bundle>.push-type.liveactivity`), driven by the same journal events that
produce notifications: an unlock starts or updates, a lock (including
auto-relock) ends.

`kind` selects the activity type and defaults to `door`. Each type has its own
push-to-start token, so a door card and the energy card never collide; the
energy card carries no `door` and lives under `kind: "energy"` (see
[Energy](#energy-opt-in)).

## People (owner only)

The first device to pair owns the install; every later device is a user. The
relay enforces this, so a user never receives what it may not see.

```
GET /devices                     # owner only; 403 otherwise
  -> 200 { "devices": [ { "id": "...", "name": "Claes' iPhone", "person": "Claes",
                          "role": "owner", "created": 1758... } ] }

POST /devices/<id>/role          # owner only
  { "role": "owner" | "user" }
  -> 200 { "ok": true }
  -> 409 the last owner cannot be demoted

POST /pair-code                  # owner only; a fresh code for a new device
  -> 200 { "code": "A1B2C3", "expires_in": 600 }
```

`GET /state` also carries the caller's `role`, `device_id` and — for a guest —
`expires`, so the app can show only what the role may.

```
POST /people                      # owner only; a person before their first finger
  { "name": "Nora" }
  -> 200 { "ok": true, "person": "Nora" }
  -> 409 a person with that name already exists
```

`GET /people` is the Personer screen and is built from **people, not phones**:
paired devices, guests who have a life but no phone (an unredeemed invitation,
or a code made under Nycklar), people who only exist as a **named slot** in the
lock (a fingerprint, PIN or RFID with no app), and their devices beneath. A slot
row carries `access_only: true` and the credential kinds it holds.

`POST /people/<person>/invite` mints a **pairing code for someone who already
exists** — no lock code is created or rotated. A guest inherits the life it
already has; a family member becomes a `user` once the phone pairs. The person
keeps their fingerprint, code, history and icon. Only one pairing code per
person is live; a new one retires the old.

```
POST /people/Bella/invite         # owner only
  -> 200 { "code": "A1B2C3", "role": "user", "expires_at": 1758...,
           "doors": [], "days": [], "guest_codes": [], "failed": [] }
  -> 409 this person already has the app / this guest's access has expired
```

```
POST /people/<person>/code      # owner only; a fresh code for an existing person
  { "doors": ["front", "back"], "expires_at": 1758..., "code": "482913" }
  -> 200 { "ok": true, "code": "482913", "failed": [],
           "doors": [ … one result per door, exactly like /guest-codes … ] }
  -> 502 the old code could not be cleared on <door>
```

A code belongs to the person, not to a slot. The person's old code slots are
cleared first (a clear that fails aborts the rotation), then the same digits are
written to every door. A guest keeps its life: doors, days, window and end date
are untouched, so a new code never changes when it works. `code` is optional and
exists so a retry can reuse the digits already shown.

`DELETE /people/<person>` removes a person who has **no phone of their own** —
a guest, or someone who only has a fingerprint. Every named slot is cleared
first (PIN, fingerprint and RFID), then any code the relay knew about, so a
template can never resurrect the person as an unnamed row. A door that cannot
be reached refuses the removal (`502` with the failing doors), because a
forgotten credential is worse than a visible person. Someone with a device is
removed from the device list instead (`DELETE /devices/<id>`).

### Guests

An owner invites a guest with a **name, the doors they may use and a window**.
The guest redeems the code with `POST /pair` and becomes a `guest` device. The
invitation also writes the guest's **life** (`guest_lives`), so the guest exists
in Personer from that moment — paired or not.

```
POST /invites                    # owner only
  { "name": "Städning", "role": "guest", "doors": ["front"],
    "days": [1, 3], "from_time": "08:00", "to_time": "17:00",
    "expires_at": 1758... }
  -> 200 { "code": "A1B2C3", "role": "guest", "doors": ["front"],
           "days": [1, 3], "expires_at": 1758...,
           "guest_codes": [ { "door": "front", "door_name": "Ytterdörren",
                              "slot": 6, "code": "4821", "until": null } ] }

DELETE /devices/<id>             # owner only
  -> 200 { "ok": true }
  -> 200 { "ok": true, "pending_doors": ["front"] } # device blocked; lock not yet confirmed
  -> 409 you cannot remove your own device, or the last owner
```

A guest invitation is **one identity**. Besides the redemption code, the relay
writes a **single guest code, identical on every chosen door**, through the
integration: `hemnyckel.create_recurring_guest` when the invitation names
weekdays (ISO, Monday = 1, mapped to the integration's lowercase three-letter
day codes with `start`/`end` times), otherwise `hemnyckel.create_guest_code`
with the invitation's expiry. The same digits are passed explicitly as `code`
to every door, so the guest never has to remember which code belongs to which
door. The guest's name rides on the slot, so a keypad entry attributes to them;
an invitation with no doors chosen covers every door, and a door whose lock
cannot be reached gets no code without failing the invitation.

`guest_codes` carries the created code(s) **once**, each with the door they
belong to — all carrying the same digits. The relay never logs or stores a code
— only the slot numbers, so the codes can be revoked later. Revoking the last
guest device blocks the device immediately. Clearing its lock codes is tracked
separately: the relay reports unconfirmed doors in `pending_doors` and retries
from its database, including after a restart. The integration checks the guest
before clearing a saved slot, so a newer guest at that slot is left alone. An
expired guest's codes are tracked the same way when its request is refused.
Update the integration before the relay to enable guarded revocations.

A guest device:

- sees **no history** (`GET /events` → `[]`) and **no presence**;
- sees and acts on **only their doors** (`POST /action` → 403 otherwise);
- is **never notified** and registers no push tokens;
- is refused entirely once `expires` has passed (403).

### Editing a guest

A guest is edited, not just created. The person is the unit — every one of their
device rows moves together, the same way a role does — and the lock codes follow,
so the guest the app shows and the code on the lock stay the same person.

```
POST /people/<person>/guest          # owner only
  { "name": "Städning", "doors": ["front", "back"],
    "days": [1, 3], "from_time": "08:00", "to_time": "17:00",
    "expires_at": 1758... }
  -> 200 { "ok": true, "person": "Städning", "doors": ["back", "front"],
           "days": [1, 3], "from_time": "08:00", "to_time": "17:00",
           "expires_at": 1758...,
           "guest_codes": [ { "door": "back", "door_name": "Källardörren",
                              "slot": 7, "code": "222222", "until": null } ],
           "failed": [], "changed": ["doors", "days"] }
  -> 400 a door is required, or the times/end date are unusable
  -> 404 unknown person
  -> 409 that person is not a guest, or the new name is already taken
```

`days` is optional: no weekdays means a simple guest that lives until
`expires_at`; weekdays mean a recurring guest whose code is written inside each
weekly window. At least one door is required, and a start time and an end time
come as a pair.

The lock codes are reconciled per door. A recurring guest whose end date did not
change is **updated in place**, so the code the guest already knows keeps
working; a door added or removed, a simple guest turned recurring (or back), or a
moved end date cannot be changed in place, so the code is **revoked and
recreated** with the new window. Any new code appears in `guest_codes` **once** —
the relay never stores or logs it, only the slot. `failed` lists the doors whose
lock could not be reached (their old code is not left behind silently), and
`changed` names the fields that really moved (`name`, `doors`, `days`, `window`,
`expires`).

`role` is not part of this call: a guest is a role, and the role endpoints
(`POST /people/<person>/role`, `POST /devices/<id>/role`) already accept only
`owner` and `user`.

### Person icons (avatars)

Every person has an icon, the way Apple does it: an **initials monogram** (the
default, drawn by the client, nothing stored), a chosen **symbol + colour**, or a
**photo** from Photos. Icons hang off a **stable, opaque person id** that never
changes when the name does, so renaming a person never detaches their icon. The
name stays authoritative for display; `id` is only an identity.

An owner may change anyone's icon; any other paired device may change **its own**
person's icon. Any paired device may read the icons, but a guest still sees no
family (their `GET /people` is empty), exactly as `/state` does.

```
GET /people                       # any paired device
  -> 200 { "people": [ { "id": "8f2c…", "name": "Elise", "role": "user",
                         "avatar": { "kind": "symbol", "symbol": "star",
                                     "color": "#FF9500", "version": 3 } } ] }
                          # an owner's rows also carry "devices" and the guest life

PUT /people/<id>/avatar           # <id> may be the opaque id or the name
  { "kind": "monogram" }
  { "kind": "symbol", "symbol": "star", "color": "#FF9500" }   # color may be null
  -> 200 { "ok": true, "id": "8f2c…", "name": "Elise", "avatar": { … } }
  -> 400 unknown symbol, a colour that is not #RRGGBB, or kind "photo" (use POST)
  -> 403 someone else's icon without the owner role

POST /people/<id>/avatar/photo    # raw image/jpeg body, at most 512 KB
  -> 200 { "ok": true, "id": "8f2c…", "name": "Elise",
           "avatar": { "kind": "photo", … } }
  -> 413 the photo is larger than 512 KB
  -> 415 the body is not a JPEG

GET /people/<id>/avatar           # any paired device
  -> 200 image/jpeg, ETag: "<avatar_version>"
  -> 304 when If-None-Match already has that version
  -> 404 when the icon is a monogram or a symbol (the client draws those)

DELETE /people/<id>/avatar        # back to the monogram; the photo is deleted
  -> 200 { "ok": true, "avatar": { "kind": "monogram", … } }
```

`avatar_version` starts at 0 and is bumped on **every** change, and is the avatar's
`ETag`. The symbol vocabulary is shared by every client:
`pawprint star heart bolt leaf moon sun house key car bike music book game flower
tree wave camera plane cup` — anything else is refused. The photo lives at
`/data/avatars/<person_id>.jpg` — so it survives an update, travels in the add-on's
snapshot, and is deleted with the person — and is **mirrored** to
`/share/hemnyckel/avatars/<person_id>.jpg` so the Home Assistant integration can
read it from the filesystem and serve it over its own authenticated view (the
add-on maps `share:rw`).

## Slots & codes (owner only)

The lock's slots are where attribution comes from: a **named slot** is what turns
a journal entry into "Elise" instead of "slot 6". These endpoints are owner
only; the relay resolves each door's slot table from Home Assistant's states
(the `sensor.*_slots` whose `lock` attribute is the door's name, using its
`entry_id` for the service call) and forwards the matching `hemnyckel.*` service.

```
GET /slots?door=front
  -> 200 {
      "door": "front", "name": "Ytterdörren",
      "capacity": { "pin": 50, "rfid": 50, "total": 100 },
      "slots": [
        { "slot": 4, "door": "front", "name": "", "occupied": true,
          "has_pin": false, "has_fingerprint": true, "has_rfid": false,
          "finger_used": false, "finger_state": "claimed",
          "fingers": [ { "label": "left index", "enrolled": "2026-09-28T10:00:00+00:00" } ],
          "credentials": ["fingerprint"] }
      ]
    }
  -> 400 unknown door

POST /slots/6/name        { "door": "front", "name": "Elise" }
  -> 200 { "ok": true, "slot": 6, "name": "Elise" }

POST /slots/6/code        { "door": "front", "name": "Elise", "code": "4821", "until": "..." }
  -> 200 { "ok": true, "slot": 6, "name": "Elise", "until": null, "code": "4821" }
  -> 400 a name is required

POST /slots/6/finger      { "door": "front", "finger": "left index" }
  -> 200 { "ok": true, "slot": 6, "finger": "left index" }
                          # the reader lights; touch it at the door. `finger` is
                          # the owner's label for the finger being enrolled - a
                          # claim, never something the lock reports back.

POST /slots/6/label       { "door": "front", "finger": "left index" }
  -> 200 { "ok": true, "slot": 6, "finger": "left index" }
  -> 400 no fingerprint is recorded in slot 6
                          # names a fingerprint the slot already holds, for the
                          # unlabelled enrolment that predates labels. No reader
                          # is lit and no template is written; the label only.

DELETE /slots/6/finger?door=front
  -> 200 { "ok": true, "slot": 6 }   # clears that slot's fingerprint template

DELETE /slots/6?door=front
  -> 200 { "ok": true, "slot": 6 }

POST /guest-codes                 # owner only, no invitation and no device
  { "name": "Städfirma", "doors": ["front", "back"],
    "days": [5], "from_time": "07:45", "to_time": "12:00",
    "expires_at": 1758..., "code": "482913" }
  -> 200 { "ok": true, "code": "482913", "failed": [],
           "doors": [ { "door": "front", "door_name": "Ytterdörren",
                        "slot": 6, "until": null, "ok": true, "error": null },
                      { "door": "back", "door_name": "Källardörren",
                        "slot": 7, "until": null, "ok": true, "error": null } ] }
  -> 200 { "ok": false, "code": null, "failed": ["back"],
           "doors": [ … ] }       # no lock took the code; nothing to show
  -> 400 a name is required / choose at least one door / times must be HH:MM
```

One guest code, written to **every chosen door**. This is the cleaner's case:
there is no pairing code and no device — the code on the lock is the whole
access. `days`, `from_time`, `to_time` and `expires_at` are optional; weekdays
make it a recurring guest whose window the integration enforces. The response is
a per-door result rather than an exception, so the app can say exactly which
doors took the code and which did not. The code is returned **once** and never
stored by the relay. A retry may pass that `code` back with only the doors that
failed: the digits the person already has then stay valid everywhere.

`fingers` and `finger_state` are passed through from Home Assistant's slots
sensor unchanged: the integration owns the labels and the policy, and the relay
only carries them. A slot with a fingerprint but no label has an empty `fingers`
list; `finger_state` is `none`, `claimed` or `confirmed`.

`code` and `until` are optional on a code call; when no `code` is given the lock
generates one and it is returned **exactly once** in this response. A code is
**write-only**: the relay never reads, logs or stores it.

A label call stays honest about *why* it failed. An unknown door is refused by
the relay (`400`) before Home Assistant is called; a slot the integration will
not label — one with no fingerprint — comes back as Home Assistant's own `400`,
its reason passed through as `{"detail": "…"}`. Only a real outage (Home
Assistant or the lock unreachable) is the clean `502 {"detail": "the lock is not
reachable right now; try again"}` — never a raw upstream error.

## Presence

Every phone watches a geofence around the house and reports when it comes and
goes. The geofence is the phone's own account, and for a long time it was the
only one. There is now a second, independent one: the **home network**. The
relay reads the phones' network readings from Home Assistant — a router's
`device_tracker` (`source_type: router`) and, where the companion app runs, its
`SSID`/`BSSID` sensors — and a phone the house can see is at home right now.

The network is **one-way evidence**: on it means home, off it means nothing at
all. iOS puts Wi-Fi to sleep when the phone rests, a phone keeps a café's network
for a while, and a sensor can read "Not Connected" at the kitchen table; none of
that is evidence of being anywhere. The relay therefore stores only home
readings. A reading is trusted for **five minutes** (`wifi_window`), which keeps
a phone that reports in bursts from flickering between sources, and it is checked
*first* — the router is not the thing that jitters at the edge of a zone. It
travels as `source: "wifi"` with an `evidence` field (`"router"` or `"wifi"`).

An unlock (app, keypad, finger or tag) is only a **hint** — a door can see an
arrival, but it is not a location, and an app unlock can be pressed from
anywhere — so it never sets presence by itself.

Presence has a **shelf life**. A geofence `home` is trusted for **4 hours**
measured from the report; after that the person reads as `away` again, with
`stale: true` and `last_home` still carrying the time of the last confirmation
(what the app can show as "senast hemma 09:17"). A phone that goes quiet — a
dead battery, a missed exit event, a geofence blip — therefore cannot pin
someone "home" for a day. A geofence `away` does not expire: away is not a claim
that needs a clock, and it stands until a later report.

Four hours is deliberate: long enough to cover an outing or a school run the
phone never explicitly reported leaving, short enough that one blip has expired
within the same half-day. An unlock can corroborate a home that has *just*
lapsed, for 30 minutes, and only that; such an entry is tagged `source: "lock"`,
never `geofence`, so the board never guesses from it. A person the relay has
never heard from — neither a geofence report nor a sighting on the network — has
no presence at all.

```
POST /presence            Authorization: Bearer <device_token>
  { "state": "home" | "away" }
  -> 200 { "ok": true }             # ignored when the device has no person

POST /settings/home       # owner only, set once for the whole family
  { "lat": 59.33, "lon": 18.06, "radius": 150 }
  -> 200 { "ok": true, "radius": 150 }
```

`GET /state` returns `home`, so every phone configures the same zone.

## Health

```
GET /health      -> { "status": "ok", "ha": true, "apns": true, "energy": false,
                      "version": "...",
                      "last_event_at": <epoch|null>, "journal_read_at": <epoch|null>,
                      "journal_ok": true, "events": <count> }
GET /api/health  -> the same
```

The root path stays open for probes; `apns` is true only when a real key is
loaded. `last_event_at` is the newest event's timestamp (the journal's **ingest**
pulse, `null` on an empty journal) and `events` is how many the relay holds, so
"is the journal still receiving?" is answerable from outside.

`journal_read_at` is the newest timestamp the **read path** actually hands back
— measured through the same `Store.events()` call `GET /events` serves from, not
a second query — and `journal_ok` says whether that read side shows the newest
ingested event (within a small slack, so an event arriving between the two reads
is not a divergence; an empty journal is healthy). The two are watched
separately on purpose: the first journal bug was invisible to an ingest-only
pulse, because the events were stored and simply never readable. When the read
path diverges the relay logs one warning naming both timestamps — once per
divergence, not per poll. The same facts are also published, retained, for Home
Assistant's MQTT bridge (see [`mqtt-bridge.md`](mqtt-bridge.md)).

## Energy (opt-in)

The relay can read one Home Assistant price sensor (a Nordpool sensor by
default, `sensor.elpris`) and answer the family's only question: when, from now
on, is the cheapest stretch long enough to run a machine? The module is **off by
default** and sensor-agnostic — the public add-on runs outside Sweden too. Turn
it on with `energy_enabled: true` and point `price_entity` at your sensor.

```
GET /energy            Authorization: Bearer <device_token>
  -> 200 {
      "enabled": true, "available": true,
      "entity": "sensor.elpris", "currency": "SEK", "unit": "kr/kWh",
      "window_minutes": 120,
      "now": { "value": 2.08 },
      "ahead": { "start": 1790…, "end": 1790…, "average": 1.42,
                 "lowest": 1.39, "highest": 1.45 },
      "days": [
        { "date": "2026-10-07",
          "slots": [ { "start": 1790…, "end": 1790…, "value": 2.08 }, … ],
          "cheapest": { "start": 1790…, "end": 1790…, "average": 1.42,
                        "lowest": 1.39, "highest": 1.45 } }
      ],
      "updated_at": 1790… }
  -> 200 { "enabled": false, "available": false }   # the module is off

POST /energy/window    Authorization: Bearer <owner_token>
  { "minutes": 120 }                                # 15–480, else clamped
  -> 200 { "ok": true, "minutes": 120 }
```

`days` holds today and — once the sensor publishes them — tomorrow, each with
its quarter-hour `slots` (for a chart) and its own `cheapest` window: the run of
`window_minutes` with the smallest sum, ties to the earliest. `ahead` is the
cheapest window that has not started yet, which is what the morning briefing
plans around. All timestamps are epoch seconds, matching the Live Activity
content-state. `window_minutes` is a **household** setting (`POST
/energy/window`, owner only), so every phone's chart, the briefing and the Live
Activity all agree; the add-on's `energy_window_minutes` is only the default.

Two pushes carry it. A **morning briefing** (once a day, at
`energy_morning_time`) names the next cheap window; the phone words it. A **Live
Activity** starts, silently, the moment a day's `cheapest` window opens, counts
down on its own, and ends when it closes — so a 02:00 window lights the Lock
Screen without a sound. Both honour the per-device `prefs.energy` object
(`{ "morning": true, "live": true }`); a guest gets neither.

## Fasström

`GET /api/energy/phases` ger `enabled`, `at` (epochsekunder), `amps` i
L1/L2/L3-ordning, `main_fuse`, `goal` och `estimated`. `null` betyder saknad
avläsning. Utan konfigurerade givare returneras endast `enabled: false`.

`GET /api/energy/phases/history?window=15m|24h|7d` ger `start`, `step` i sekunder
och `series` med en rad per fas. Värdet i varje cell är intervallets registrerade
maxvärde eller `null`. `15m` använder Recorder-historik (5 s/intervall);
`24h` och `7d` använder avslutade Recorder-intervall om fem minuter respektive
en timme. Data gäller hushållet; både livevärden och historik kräver
parkopplad ägare eller familjemedlem.

Ange `phase_current_entities` som tre kommaseparerade Home Assistant-sensorer
i L1/L2/L3-ordning. Sensorerna ska rapportera ampere och vara inkluderade i
Recorder, med `state_class: measurement` för 24 h och 7 dagar. Sätt
`phase_current_estimated` om strömmen uppskattas, exempelvis från aktiv effekt
delat med spänning. Huvudsäkring och jämförelsemål konfigureras med
`phase_main_fuse_amps` respektive `phase_goal_amps`.

## Maskinloggen

Parkopplade ägare och familjemedlemmar kan läsa `GET /api/energy/machines`.
Svaret innehåller maskinlistan, senaste körningarna, kvalitet, uppskattade
lastprofiler och individuellt aviseringsval. Körningarna innehåller inga
personnamn. `POST` på samma sökväg markerar start med `id` (UUID för säker
omförsökning), `machine` och `start` (epochsekunder). `PUT /…/machines/{id}`
rättar `machine`, `start` och `end` för en manuell körning. `DELETE` tar bort
en markering. Givarstyrda tider går att ta bort, men inte att redigera.

Aktivera add-on-alternativet `machine_lab_enabled` med tre fasgivare
konfigurerade. Reläet samplar faserna var femte sekund för att kunna rätta
starter i efterhand. Råproven sparas lokalt i sju dagar; körningarna och deras
sammanfattningar visas i 30 dagar. För automatisk loggning anger man en
diskmaskinssensor i watt i `dishwasher_power_entity`. Ägaren kan slå på
avläsningen med `PUT /api/energy/machines/auto` (`{"enabled":true}`).
`PUT /api/energy/machines/alert` sätter motsvarande aviseringsval per telefon.

Ägaren använder `PUT /api/energy/machines/catalog/{id}` för att lägga till
eller redigera (`title`, `minutes`, `phase_count` eller `null`, `portable`,
`archived`). Med `phase_assignment_editable` i översikten stöds även
`connected_phases`: en lista med unika husfasindex (0 för L1, 1 för L2,
2 för L3), eller `null` för okänd anslutning. När listan anges ska
`phase_count`, om det är känt, stämma med listans längd. Portabla maskiner
har inget fast fasval. `observed_phases` kommer från mätningarna; om en
inlärd profil avviker från angiven anslutning visas inga start- eller
fasflyttsråd. Nya id:n är `custom_` följt av ett UUID som 32 gemena hextecken.
Arkivering döljer startvalet, men samma id och namn kan fortfarande visas i
historiken.

Med `wall_connector_entity_prefix: tesla_wall_connector` läses laddboxens
`vehicle_connected` och `contactor_closed` från binära givare, samt `total_power`
(kW) och `phase_a_current`/`phase_b_current`/`phase_c_current` (A) från sensorer
med samma prefix. `wall_connector` i översikten innehåller status, watt och
A/B/C i boxens egen ordning. Endast ägaren kan slå på automatisk loggning av
aktiva laddpass via `PUT /api/energy/machines/ev-auto` (`{"enabled":true}`).
Automatiken börjar efter tre positiva prover och avslutar efter en minut
utan bekräftad laddning; otillgänglig telemetri räknas inte som avslut.

## Proximity unlock

The door node hands the phone a signed, single-use offer over BLE. The phone
signs a challenge built from it and posts both here; the relay verifies two
signatures and a fresh counter before it touches the lock. The wire format is
in `docs/proximity.md` (hemnyckel/integration).

```
PUT /device/key        { "pubkey": "04…" }   bind this phone's signing key
PUT /nodes/{door}      { "name", "pubkey", "enabled" }   owner only
GET /nodes                                   the registered nodes
POST /proximity/unlock { door, counter, node_epoch, node_nonce,
                         client_nonce, presence, node_sig, sig }
  -> 200 { ok, dry_run, door, counter }       verified; nothing opened
  -> 403 { detail: "replay" | "not_home" | "outside_window" | … }
```

- The **door id is derived from the lock entity**, never taken from the request.
- Both signatures are ECDSA P-256 over the prehashed SHA-256 digest.
- An offer is **single-use even when the answer is no** — the row is written
  before policy runs, so a refused offer cannot be retried.
- `proximity_enabled: false` (the default) verifies and answers `dry_run: true`
  without touching the lock.
- A door may name a `presence_entity` (a camera's person detector). When it
  does, that entity must be `on` for an unlock — per door, so a door without
  a camera is unaffected. This is what makes "at the door" mean *outside*
  the door.
- Every refusal is logged with its reason and the presence that decided it
  (`presence=<state>/<source> stale=<bool>`), because a refusal before the
  replay row leaves no other trace. `/state` carries `proximity: true|false`
  so the app only runs its approach monitor when the house has it on.

## Event object

See `shared/events.schema.json`. In short:

```
{ "id", "ts", "door", "person", "slot", "action": "lock"|"unlock",
  "source": "keypad"|"finger"|"tag"|"auto"|"unattributed",
  "method": "free text", "door_open": true|false }
```

## Security

- Pairing codes are single-use and time-limited.
- Per-device bearer tokens; revocable from the add-on.
- HTTPS only (LAN, VPN or Home Assistant Cloud). No vendor cloud.
- The relay stores APNs tokens and preferences locally, and nothing else.
