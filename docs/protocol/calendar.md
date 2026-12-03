# Calendar

Calendar events inside a space — meetings, birthdays, shared
household events — plus per-user RSVPs that federate back.

## Scope

- **HFS**: both sides. Creates events, federates edits, records
  RSVPs.
- **GFS**: uninvolved.

## Event types

Space-scoped:
`SPACE_CALENDAR_EVENT_CREATED`, `SPACE_CALENDAR_EVENT_UPDATED`,
`SPACE_CALENDAR_EVENT_DELETED`, `SPACE_RSVP_UPDATED`,
`SPACE_RSVP_DELETED`.

Personal-calendar (cross-household invites — §23.60):
`PERSONAL_CALENDAR_EVENT_CREATED`,
`PERSONAL_CALENDAR_EVENT_UPDATED`,
`PERSONAL_CALENDAR_EVENT_DELETED`,
`PERSONAL_CALENDAR_RSVP_UPDATED`,
`PERSONAL_CALENDAR_RSVP_DELETED`.

`SPACE_CALENDAR_EVENT_CREATED` / `_UPDATED` carry the per-occurrence
`capacity` (a non-negative integer, `null` for no cap) so member
households enforce the same cap on RSVPs — additive: an older receiver
ignores it, and a receiver keeps the cap it holds when the field is
absent (an older sender). A moderation release carries it only to a v_56
household, whose release check compares it with the reviewed item (a
create's cap, an edit's new or cleared cap, else the held row's); an
older household gets the release without it (`legacy_payload`), since its
fail-closed release check refuses a key it does not classify. The §25.6
`calendar` sync record carries it too.

`SPACE_SCHEDULE_RESPONSE_UPDATED` is unrelated — it's for schedule-poll
votes (Doodle-style availability), not calendar event RSVPs.

## Flow — create event + RSVP

```mermaid
sequenceDiagram
    autonumber
    participant U as User (HFS A)
    participant A as HFS A
    participant B as HFS B
    participant V as User (HFS B)
    U->>A: POST /api/spaces/{id}/calendar/events
    A->>A: persist event
    A->>B: SPACE_CALENDAR_EVENT_CREATED
    B->>B: persist + flush pending_federated_rsvps
    V->>B: POST /api/calendars/events/{id}/rsvp (status, occurrence_at)
    B->>B: persist RSVP (event_id, user_id, occurrence_at)
    B->>A: SPACE_RSVP_UPDATED<br/>(event_id, user_id, occurrence_at, status, updated_at)
    A->>A: upsert RSVP and broadcast counts
```

## Creator-bound event ids (v_36)

A new space event's id is **owner-bound** to its `created_by` and space
(`federation/owner_bound_id.py`, kind `space-calendar-event`), so only the
creator's household can announce it: `SPACE_CALENDAR_EVENT_CREATED` /
`_UPDATED` for an event not held yet, and the §25.6 sync receiver, refuse
(WARNING) a bound id claimed for anybody else or for another space. A host
relay or resume replay stays valid; an edit keeps the stored attribution;
a legacy (uuid4) id keeps the first-come rule. See
[`spaces.md`](./spaces.md) and the v_36 row in
[`capabilities.md`](./capabilities.md).

## RSVP propagation

`SPACE_RSVP_UPDATED` carries `{event_id, user_id, occurrence_at,
status, updated_at}` in the encrypted payload (routing fields stay
plaintext per §25.8.21). The receiver's inbound handler tries to
`upsert_rsvp` directly; if the event hasn't propagated yet (FK miss
on `event_id`), the RSVP is buffered in `pending_federated_rsvps` and
flushed when the event lands. `SPACE_RSVP_DELETED` follows the same
shape and buffers as `status="removed"` so an out-of-order delete is
honoured at flush time rather than resurrected. The buffer keys a date as
one UTC instant, so a withdrawal spelt otherwise (milliseconds, another
offset, `Z`) still clears or replaces the answer it withdraws; the flush
stores a series' answer under the series' own spelling of that date
(`series_answer_key`).

**Last writer wins by the sender's stamp, on every path.** One rule
(`answer_supersedes`) decides every answer and withdrawal a household
stores — live, buffered, flushed and synced, space RSVPs and personal
invite answers alike: an answer replaces (a withdrawal removes) the one
held for that person and date only if its `updated_at` is not older.
Stamps compare as instants; a naive stamp is UTC; a stamp that names no
instant, or one more than 300 s ahead (the clock-skew limit), counts as
the answer's arrival here. The check runs inside the write's own
transaction, so a flush and a live answer racing on one key never let the
older win. Within one buffered key the newer stamp is kept, not the later
arrival. A household writing a person's own answer over an older one (a change
of mind) stamps it strictly after the answer it replaces — later than now only when that stamp runs
ahead of our clock — so it wins on every household whatever order the two
arrive in. A write by another household on a person's answer — an
organiser approving, waitlisting or denying a request, a household
promoting a waitlist — is authorised by the transition, not its stamp: it
is stamped exactly one microsecond after the answer it settles
(`answer_stamp_settling`), and every receiving household applies it so
(never above the stamp sent). Every household stores the same stamp
whatever its clock; only the person's own household gets the ±300 s
skew allowance for its own answers. Not covered: a withdrawal leaves nothing behind (no
tombstone), so an answer sent before it and delivered after it lands
again — on a member household until the host's daily full stream drops it
(sync's snapshot rule), on the host until the person answers again. And
a settle that reaches a household before the re-request it settles is
applied there to the older request, then the late re-request supersedes
it: that household shows "requested" while the others show the settle,
until the host's full stream (members) or the person's next answer (the
host). A waitlist is promoted oldest stamp first, and a waitlisted row's
stamp follows the request it settled, so the queue follows each
requester's own request time.

The buffer is bounded by an hourly sweep
(`SpaceCalendarReminderScheduler` → `gc_pending_rsvps`) that drops rows
received more than 7 days ago whose event still hasn't arrived (e.g.
cancelled upstream) — and rows no flush drains (buffered under another
space; the buffer is keyed by space, so such a row never holds this
space's key). An out-of-order answer overtakes its event
by minutes, and a household that was away gets the event with the host's
answers by sync anyway, so a week is generous.

### A moved event keeps its answers

RSVPs and reminders are keyed per occurrence; a one-off event has one,
its start. When a one-off event's start moves, its RSVPs (going, maybe,
declined, requested, waitlist) and its people's reminders move with it —
the database does it in the same statement that stores the new start
(trigger `space_calendar_events_rsvps_follow_start`, migration 0161, which
also re-keys the answers earlier moves stranded). The
host and every member household run it on the
`SPACE_CALENDAR_EVENT_UPDATED` (or §25.6 sync record) they already
receive, so nothing new rides the wire and the going list, the seat count
and the waitlist read the same everywhere. An RSVP sent before the move
but delivered after it (a slow route, the buffer above, an older host's
sync record) lands on the moved start: for a one-off event the repository
resolves any named occurrence to the start (`upsert_rsvp`, `remove_rsvp`,
`list_rsvps`), and the live authorship rule judges it against the moved
row. A reminder's `fire_at` follows the new start and it is armed again
when that time is ahead. Until 2026-11-30 a move left every answer under
the old start: the going list read empty and a capped event counted its
seats from zero.

A recurring series is not re-keyed: its answers name dates of their own,
and moving the series is a new set of dates; an answer for a date the
series no longer has stays unseen (as before). Only the rows under the
old start of an event that is one-off before and after the edit move.
A row already under the date it moves onto can only be a stray (an
older move's, or a dropped series rule's answer for that date), so it is
cleared first — it never becomes anybody's answer (migration 0164, the
same rule in the personal-invite trigger) — and nothing else is deleted:
any writer may edit an
event, so an edit that drops a series' rule (or puts it back) must not
fold or lose its per-date answers. A row of a one-off event under any
other date is no answer to it — no read counts, exports, syncs or acts
on it — and comes back only if the event becomes a series again.

### An answer to a series names one of its dates

**A space series.** An RSVP to a recurring space event names one of the
series' own dates — its start, or a date its rule emits within the
expansion cap — spelt as the range read spells it (`domain/calendar.py`
`series_answer_key`, which never raises on a rule or date a peer chose).
`SqliteSpaceCalendarRepo.upsert_rsvp` refuses anything else, so every
writer is held to it: a local answer (the service
resolves it first and answers 422), a live `SPACE_RSVP_UPDATED`, a
buffered one, and a §25.6 sync record — and a refusal is no error on any
of them. Withdrawals, reads and the sync's clean-up keep using the stored
key as it is.

Out of order: an answer for a date a rule edit adds can overtake that
edit. The receiving household then buffers it (`pending_federated_rsvps`)
instead of dropping it; every later live or synced update of the event
flushes the buffer, so it lands once the date exists. A later live answer
or withdrawal for the same date clears what waited there, so the edit
never lands an answer that was taken back (a withdrawal that finds
nothing leaves nothing behind). The buffer holds at most 16
answers per person and event, and an answer the event still refuses is
kept for a day after it arrived, then dropped — no household can grow it,
or each flush's work, without bound. An answer for a date a later edit
removed is not stored when it arrives late: it names no date the series
still has.

**A personal invite** takes one answer per person, a series included:
`SqliteCalendarRepo.upsert_rsvp` keys every answer to an invite to its
start (series or not) and then drops whatever else that person held for
it (an answer under a start the event has since moved from, or a date a
peer named), and a withdrawal clears the person's answer whatever date it
names. So no household can pile rows under its invitee, and a moved
series keeps one answer.

### Personal-calendar RSVPs answer one invite

`PERSONAL_CALENDAR_RSVP_UPDATED` / `_DELETED` flow from an invitee's
household back to the organiser's, carrying the organiser's local
`event_id` and the responding `user_id`. The organiser applies one only
when all of these hold, and otherwise drops it with a WARNING:

- the event exists here and was organised here (never an inbound
  `origin='remote_invite'` mirror — replies flow organiser-ward only);
- `user_id` is on the event's `attendees` — the list the invite was
  fanned out from, so the event was actually shared with that user's
  household;
- `user_id`'s home household (`remote_users.instance_id`) is the
  envelope's `from_instance` — so a household never answers for a local
  member or for another household's invitee.

The answer's `updated_at` is stored as one UTC instant, never as sent: a
re-spelt instant is no change, and a stamp that names no instant (or none
in range) counts as missing and is stamped on arrival. Answers and
withdrawals take the same last-writer-wins rule as a space RSVP (above): a
delayed older one changes nothing.

The invitee answers in the app on their own copy of the invite
(`POST` / `DELETE /api/calendars/events/{id}/rsvp`, the same route and
the same going / maybe / can't-make-it buttons as a space event; stored
and sent as `accepted` / `tentative` / `declined`). Only that invitee may
answer — household trust lets a member read another's calendar, never
answer for them — and nothing is stored on receipt of the invite, so an
unanswered invite reads as unanswered on both households (`0163` dropped
the old receipt default). The organiser's household reads who answered
what with `GET /api/calendars/events/{id}/rsvps`; an open view of it
stays live — when an answer is stored or withdrawn the household gets a
`calendar.rsvp_updated` WebSocket frame naming only the event and its
calendar, and the view refetches (only a real change sends one; the frame
never leaves the household). Answers go only between
the two households (direct, or over the encrypted relay as any envelope);
no other household and no GFS reads them.

```mermaid
sequenceDiagram
    autonumber
    participant V as Invitee (HFS B)
    participant B as HFS B
    participant A as HFS A (organiser)
    participant O as Organiser
    A->>B: PERSONAL_CALENDAR_EVENT_CREATED (attendee_user_ids)
    B->>B: store the invitee's copy (origin=remote_invite), no answer
    V->>B: POST /api/calendars/events/{copy id}/rsvp (status=going)
    B->>B: invitee's own copy? store accepted
    B->>A: PERSONAL_CALENDAR_RSVP_UPDATED (event_id, user_id, status)
    A->>A: invited + from their household? store
    A-->>O: WS calendar.rsvp_updated (event_id, calendar_id)
    O->>A: GET /api/calendars/events/{id}/rsvps
```

No extra table records the invitation: the attendee list plus each
remote user's home instance already prove it
(`PersonalCalendarInboundHandlers._authorised_rsvp_event`;
`tests/protocol/test_personal_calendar_rsvp_scope.py`).

### A protected account's invites follow the DM rule

One rule decides whether a protected account (§CP) may send to a
household: the DM rule (§CP.F3 — only a confirmed paired household
allowed to see her by the admin's per-pair visibility,
`peer_user_visibility` (a protected account: only after an admin allows
it); owner rule 2026-12-02: "Protected accounts can
get DMs from connected households that are allowed to see them". How the
pair came about, QR or the §11 trust relay, does not matter). An invite
answer is a message to
the organiser's household, so it asks the same helper
(`ProtectionGateMixin._may_message_household`, with the guardian block
in `_may_exchange`) rather than a rule of its own (owner decision
2026-12-01):

- **Answering.** A protected invitee answers, or withdraws an answer to,
  an invite only from a household it may message; otherwise
  `403 INVITE_ANSWER_NEEDS_GUARDIAN` and nothing is stored or sent. A
  guardian block (§CP.F2) between invitee and organiser refuses it too
  (`INVITE_ANSWER_REFUSED`). `GET …/rsvps` says the same up front
  (`can_answer`, `answer_refused`), so the app shows the buttons off with
  the reason.
- **Inviting.** The invite is itself a send: a protected organiser
  invites nobody of a household it may not message, nor someone a
  guardian blocked (`403 INVITE_NEEDS_GUARDIAN`). Whoever edits an
  event sends the change too, so a protected member may edit an event
  (their own or, by household trust, another member's) only while the
  rule lets them reach every attendee the change goes to — so the
  organiser's own edit of an event stored before she was protected is
  refused until she drops the attendees the rule refuses, while another
  (unprotected) member's edit reaches only the attendees still allowed.
  The event names its calendar and that calendar's owner, so the rule
  holds for the owner too: an (adult) member's invite from a protected
  account's calendar goes to nobody she may not reach (`403
  INVITE_NEEDS_GUARDIAN`), and an edit of such a stored event skips them.
  A deletion goes to everyone, and carries the event id only, never its
  content.
- **Receiving an invite.** An invite does not land on a protected
  account's calendar when it comes from a household the account may not
  message, or from an organiser a guardian blocked. A copy held from
  before (the account was protected later) stays, unanswerable, until
  its organiser changes it: a change the rule refuses removes the copy,
  so no new content from that household ever lands; a deletion still
  removes it. A guardian block takes that organiser's held invites off
  the account's calendar at once, and so does turning protection on for
  blocks set earlier (`CalendarService.on_guardian_block` /
  `on_account_protected`, the general §CP hooks).
- **The organiser's side.** An answer is not stored when the organiser
  is a protected account that may not message the answering household,
  or a guardian block separates organiser and answerer. A withdrawal only
  removes, so it is still applied. Answers stored before a block go too:
  a guardian block removes the blocked person's answers from the events
  the protected account organised, and so does turning protection on for
  blocks set earlier (the same two hooks); nothing is sent, and an open
  answers list drops them live (`calendar.rsvp_updated`).

Every refusal is silent on the wire: nothing goes back, so another
household never learns who is protected. Space events are not under
this rule: a protected account sits in a space only through a path its
guardian controls, so its space RSVPs are unchanged
(`tests/protocol/test_protected_invite_answers.py`).

## Feed surface (Phase B) — opt-in (§23.15)

A calendar event can mirror to the space feed as a `PostType.EVENT` post
via :class:`CalendarFeedBridge`, but the mirror is **opt-in**: events live
in the Calendar tab and only post to the feed when the creator ticks
"announce in feed" (`CalendarEvent.announce_in_feed`, default False —
matching the Bazaar tab). The flag federates on the calendar event so a
member household's bridge makes the same decision; **absent on an older
sender it defaults to True** (the historic always-mirror behaviour), so
events from un-upgraded peers still surface in the feed. The bridge
subscribes to `CalendarEventCreated` / `CalendarEventUpdated` /
`CalendarEventDeleted` on the bus and:

* **Created**: when `announce_in_feed` is True, writes a single
  `Post(type=EVENT, linked_event_id=<id>, content=<summary>)`. Idempotent
  — duplicate creates (e.g. local + federation replay) are no-ops. When
  False, no post is written.
* **Updated**: rewrites the post body when the title changes (otherwise
  no-op).
* **Deleted**: soft-deletes the linked post; the row + comment thread
  remain readable as history.

Recurring events get **one** post per series, not per occurrence — the
feed card is the entry point and members RSVP per occurrence via the
existing endpoint.

**An event first learned by §25.6 sync gets the card too.** Sync carries
no card but the host's (every household mints its own; a member
provider's card and sync pages' cards are skipped), so the sync receiver (`receive_calendar.py`, `_announce_new`)
publishes `CalendarEventCreated(synced=True)` when a record stores an
event this household did not hold — read back after the write, so an
occurrence-shaped id (`<series>@<start>`) is never announced. The bridge
writes this household's card as for a live create; open calendars get
the `calendar.created` frame; the notification service and the HA bridge
skip a `synced` create — **no bell, no HA event**, as for a post learned
by sync. A one-off event that has already ended gets no card (a joiner
catching up on the past); a series always counts as upcoming. The card is
dated no later than the event's start (in UTC): a series running since
long ago lands back at its start, not on top of the feed; an event still
to come is dated now. The record carries no creation time, and the host's
own card, with its original date, is the card whenever the host's stream
brings it. Live and
sync in either order — or racing each other — give one card: the bridge
inserts the card with one conditional statement (`insert_event_card`,
only while no post links the event) and announces it only when that
insert happened; a held event is never re-announced as new.

`space_posts.linked_event_id` is a plain TEXT column with a partial
index (`idx_space_posts_linked_event`); no FK because an `ON DELETE SET
NULL` cascade would race the bridge's own soft-delete handler.

## iCal export (Phase F)

Members can subscribe to a space calendar in their native calendar
app via `GET /api/spaces/{id}/calendar/export.ics?token=<feed-token>`.
The token is per-(user, space), revocable, and the only credential
the URL carries — the auth middleware is configured with a public
path pattern matching `/api/spaces/[^/]+/calendar/export.ics$` so
desktop calendar clients can refresh without OAuth.

The serializer (`socialhome/serialization/ics.py`) emits RFC 5545
VCALENDAR with VEVENT (UID = event_id, DTSTART/DTEND, SUMMARY,
DESCRIPTION, RRULE pass-through) and VALARM blocks populated from
the caller's `space_calendar_rsvp_reminders` rows. ATTENDEE lines are
deliberately omitted — leaking handles to third-party calendar apps
crosses a privacy line. RSVPs stay in-app.

Per-event download — `GET /api/calendars/events/{id}/export.ics` —
is member-only via the standard auth flow (no token in URL).

Conditional GET via a **weak** ETag: `sha256` of the body without its
`DTSTAMP` lines, truncated (`serialization/ics.py` `feed_etag`). Every
VEVENT's `DTSTAMP` is the render time (no revision time is stored), so a
hash of the whole body changed every second and a polling client never got
a 304. Apple
Calendar / Google Calendar honour the `Cache-Control: max-age=900`
header and skip refetches within the window.

## iCal interop

`POST /api/calendars/{id}/import_ics` parses an iCal file and creates
one event per `VEVENT`. Each resulting event federates individually
— there is no iCal-level federation envelope.

Re-importing is idempotent per `VEVENT`: the importer derives the
event's `client_event_uuid` as `uuid5(namespace, UID + "\x1f" +
RECURRENCE-ID)` (32 lowercase hex; `calendar_import_service.ics_import_key`),
so the same `UID` lands on the existing row through the normal
create-as-update path (`ux_calendar_events_fanout`) and federates as
`PERSONAL_CALENDAR_EVENT_UPDATED` rather than a second
`PERSONAL_CALENDAR_EVENT_CREATED` (attendees, RSVP toggle and cover
set in the app are kept, so invitees keep receiving the update).
`RECURRENCE-ID` is part of the key so
a series and its per-occurrence overrides stay separate rows. A `VEVENT`
without a `UID` keeps the always-insert behaviour, and events removed
from the file are not deleted (import is not a sync). Events imported
before this key existed have none, so their first re-import adds one
more copy; after that it converges.

Export works the same way:
`GET /api/calendar/{calendar_id}/export.ics` emits the caller's view
of the calendar, including federated events from remote HFS instances
the caller is peered with.

## Capacity, request-to-join and waitlist (Phase C)

`space_calendar_events.capacity` is an optional per-occurrence cap.

* **NULL** — open RSVP, the original three-state flow (going / maybe /
  declined). No host approval involved.
* **INTEGER >= 0** — capped event. A member's "going" RSVP becomes
  `requested` (pending host approval). On approval, the row is promoted
  to `going` if a seat is free, otherwise to `waitlist`. Declined / removed
  "going" RSVPs auto-promote the oldest `waitlist` row. Raising the
  capacity (`update_event`) also drains the waitlist.

The event creator is auto-RSVP'd as `going` for the first occurrence at
create time, even on a capped event — they're implicitly attending and
shouldn't have to approve themselves (not for an event a moderator's
household releases for a creator of another household — that household
cannot speak for them, so no RSVP is recorded). That RSVP goes to the member
households as a `SPACE_RSVP_UPDATED` right after
`SPACE_CALENDAR_EVENT_CREATED`, like any other (until 2026-11-30 it stayed
on the creating household, so the others counted one going fewer — and a
capped event's free seats wrong — until a §25.6 sync).

The approver gate is **event creator OR space admin/owner**, enforced
in the route layer (`POST /api/calendars/events/{id}/approve`). The
service layer does not own a "who can approve" check because it would
need a circular dependency on `SpaceService`.

`maybe` never counts toward capacity — it's an "interested but not
committed" signal.

## Reminders + cancellation/update push (Phase D)

`space_calendar_rsvp_reminders` stores per-(event, user, occurrence,
offset) reminders — at most a year before the occurrence and at most 10
per person and occurrence. `SpaceCalendarReminderScheduler` polls fire_at on a
30 s cadence and emits `EventReminderDue` events; the notification
service translates each into a push + an in-app row.

`CalendarEventDeleted` snapshots the cohort of people still coming
(`going` / `maybe` / `waitlist` / `requested` — `RSVPStatus.STILL_COMING`)
before the FK CASCADE wipes their RSVPs. The notification service uses
that snapshot to push "Event cancelled: …" to them.

`CalendarEventUpdated` carries `material_changes` — a tuple of field
names that changed (`summary`, `start`, `end`, or `capacity_down`).
The push handler skips cosmetic-only updates (description, attendees,
rrule, all_day, capacity_up) so members don't get notification spam
from incidental edits.

**Every household tells its own people.** RSVPs federate, so each
member household holds the whole cohort; no message beyond the
`SPACE_CALENDAR_EVENT_UPDATED` / `_DELETED` it already receives is
needed. The household that made the change raises the two events from
`SpaceCalendarService`; every other household raises the same events
from its inbound handler (the material changes diffed against the row
it held, the cohort read before the delete). The inbound handler's event
carries the gated space as its `calendar_id` — a space event's calendar
is its space, never the sender's `calendar_id` — so open calendars get
the `calendar.*` frame from the space's members only. Each then notifies only its
**local** users in the cohort — once each, however many occurrences they
answered — never the person who made the change (the payload's
`actor_user_id`), nor anyone who blocked them or whom a guardian block
separates from them. Push titles stay generic (§25.3); the event summary
is on the in-app row only.

## Personal-calendar mirror for "going" RSVPs

Accepting "going" on a space calendar event drops a mirror onto the
member's personal calendar so their own calendar reads as a single
view of "everything I'm committed to" — household events plus space
commitments — without flipping back to the space surface to check.
Switching the RSVP back to maybe / declined / waitlist (or removing
it entirely) drops the mirror; deleting the source event drops every
mirror; editing the source flows through to every mirror.

```mermaid
sequenceDiagram
    autonumber
    participant U as User
    participant S as SpaceCalendarService
    participant Bus as EventBus
    participant Bridge as SpaceRsvpMirrorBridge
    participant Cal as CalendarRepo (personal)
    U->>S: rsvp(event_id, status="going")
    S->>S: upsert_rsvp
    S->>Bus: SpaceRsvpChanged(status="going")
    Bus->>Bridge: dispatch
    Bridge->>Cal: save_event(mirror, mirrored_from=source_id)
```

The mirror id is deterministic (`sm_<user>_<source>`), so a
re-delivered RSVP collapses onto the same row instead of duplicating.
``requested`` (capped-event request-to-join) also produces a mirror —
otherwise a member's pending request would be invisible on their own
calendar. ``waitlist`` does not.

Recurring events are mirrored as the seed row (rrule preserved) — v1
limitation: per-occurrence partial attendance isn't reflected on the
personal calendar, the list expansion shows the whole series. The
authoritative per-occurrence RSVP state stays on the space side.

Local-only — the mirror exists on the RSVP-er's home instance.
Remote users RSVPing on our hosted spaces do NOT get a mirror written
locally; their own instance handles the mirror when it processes the
matching `SPACE_RSVP_UPDATED`.

An edit reaches the mirrors on whichever path the household learns it:
a local edit, a live `SPACE_CALENDAR_EVENT_UPDATED`, or a §25.6 sync
record. The sync receiver publishes the same `CalendarEventUpdated`
(with the material changes against the row it held) when a record
really changed a held event — read back after the write, so a full
stream that re-sends what is held publishes nothing, and a live update
arriving after the sync finds nothing changed (nobody is told twice).
So a move learned only by sync also moves the mirrors, the feed card and
open calendars, and tells the people coming, as a live update does.

Implementation: `socialhome/services/space_rsvp_mirror_bridge.py` —
subscribes to `SpaceRsvpChanged`, `CalendarEventUpdated`,
`CalendarEventDeleted` on the in-process event bus;
`federation/sync/space/receive_calendar.py` (`_announce_update`).

## Recurring events

Events carry an optional RRULE. The authoritative event row lives on
the host HFS; when a user RSVPs to a single occurrence of a recurring
event, the RSVP carries an `occurrence_at` (UTC ISO-8601) and the
service stores one row per `(event_id, user_id, occurrence_at)` —
each instance has its own response. For non-recurring events,
`occurrence_at` defaults to `event.start`. Recurring-event RSVPs
without `occurrence_at` are rejected at the service layer; the
frontend always sends one (defaulting to the next-upcoming
occurrence).

## Deleting a space event

A space event delete — local, or a live `SPACE_CALENDAR_EVENT_DELETED` —
keeps the row as a tombstone (migration 0085): `deleted_at` /
`deleted_by` (the deleter, or the approver of a reviewed delete) set,
summary / times / description / location / cover blanked. Its RSVPs and
RSVP reminders go with it (trigger), and the feed bridge removes the
announcement post. A recurring event is one row, so the tombstone covers
the whole series; RSVPs are per occurrence and all go. No read returns a
tombstone and no create, update, RSVP or sync record brings the id back.

A household that missed the delete learns it from the §25.6
`calendar_deleted` resource (`{id, created_by, created_at,
actor_user_id}` — never content), applied under the live delete rule: a
writer household, the space's `calendar` level for the actor. Only the
host's stream stubs an event never held here, and only for an id
owner-bound to its `created_by` in this space. See
[`sync.md`](./sync.md#sticky-calendar-event-gallery-and-zone-tombstones).

## AI-assisted import

`import_image` and `import_prompt` endpoints call an LLM to extract
event data from an uploaded poster or a free-text prompt. The
resulting events are created via the same code path as manual events,
so they federate identically.

## Personal calendar invites (§23.60)

Personal calendars are per-household-member. Events authored on a
member's calendar stay local unless the organiser invites a
**cross-household** friend — i.e. a member of a confirmed paired
peer instance. Local household members never appear in the invite
picker; coordinating with a household member is done by switching
the dialog's "Add to calendar" target to that member's personal
calendar (any active household member may write to any other
member's personal calendar — the household is the unit of trust).

```mermaid
sequenceDiagram
    autonumber
    participant U as Organiser (HFS A)
    participant A as HFS A (organiser instance)
    participant B as HFS B (recipient instance)
    participant V as Recipient (HFS B)
    U->>A: POST /api/calendars/{id}/events (attendees=[u-bob@B])
    A->>A: validate — attendee must be on a confirmed pair
    A->>A: persist event (origin='local')
    A->>B: PERSONAL_CALENDAR_EVENT_CREATED<br/>(payload: summary/start/end/.../attendee_user_ids)
    B->>B: mirror into u-bob's calendar (origin='remote_invite')
    V->>B: POST /api/calendars/events/{id}/rsvp (status='accepted')
    B->>A: PERSONAL_CALENDAR_RSVP_UPDATED<br/>(event_id=organiser's id, user_id, status)
    A->>A: upsert calendar_event_rsvps
```

Inbound mirrors materialise as `calendar_events` rows with:
- `origin = 'remote_invite'` (default is `'local'`)
- `remote_event_id` = the organiser's local id (for RSVP routing back)
- `remote_instance_id` = the organiser's instance id

Row id is deterministic — `_mint_event_id(remote_instance,
remote_event, recipient_user_id)` — so a redelivered envelope
collapses onto the same row.

#### Receiver rules

`PERSONAL_CALENDAR_EVENT_CREATED` / `_UPDATED` / `_DELETED` may touch
only the sending household's own mirror of its own event. The row id is
a truncated derivation, so it is a lookup key, never proof of
ownership — the stored row's provenance is. The receiver drops the
event (or that recipient's part of it) with a WARNING when:

- `organizer_user_id`'s home household is not the envelope's
  `from_instance` — a local member, a third household's user, or an id
  this household doesn't know. Honest senders always publish their own
  local author (`event.created_by`), known here via `USERS_SYNC` /
  `USER_UPDATED`; an author hidden from this household by the sender's
  per-peer visibility list is therefore unknown and their invite is
  dropped (fail closed);
- a row already exists at the derived id but is not a
  `origin='remote_invite'` mirror with `remote_instance_id =
  from_instance` and `remote_event_id` = the payload's `event_id`
  (a local event, another household's mirror, or a mirror of a
  different remote event) — for create, update and delete alike;
- on create/update, that existing mirror is not on one of the
  recipient's own personal calendars.

Only local users get a mirror (no answer is stored on receipt): an
attendee id that isn't in this household's `users` table — the
sender's own users, a third household's users, unknown ids — produces
no row. The attendee-less delete fallback looks the mirror up by
`(from_instance, remote_event_id)`, so it is bound by construction
(`PersonalCalendarInboundHandlers._foreign_row_reason`;
`tests/protocol/test_personal_calendar_event_scope.py`).

A shared household event is fanned out as one `POST` per picked
calendar, every row carrying the same client-minted
`client_event_uuid`. Since migration `0047` that pair is unique per
calendar (`ux_calendar_events_fanout`), so a **re-POST** of an
existing `(calendar_id, client_event_uuid)` resolves to an update of
the stored row rather than a second copy — and therefore emits
`PERSONAL_CALENDAR_EVENT_UPDATED` where it previously emitted
`PERSONAL_CALENDAR_EVENT_CREATED`. No wire shape changed and no
capability bump is needed: `PersonalCalendarInboundHandlers.attach_to`
registers the same handler for both event types and upserts on the
deterministic row id above, so a peer that never saw the original
create still materialises the mirror from the update.

Validation rejects local user_ids (422 — household members
coordinate via the calendar selector, not the invite picker), unknown
user_ids, and remote user_ids whose home instance isn't a confirmed
pair.

#### A moved invite keeps its answers

Invite answers (`calendar_event_rsvps`) are keyed per occurrence, like
space RSVPs; a one-off event has one, its start. When a one-off event's
start moves, the answers under the old start move with it, in the same
statement that stores the new start (trigger
`calendar_events_rsvps_follow_start`, migration 0162, which also re-keys
the answers earlier moves stranded). The organiser's household runs it on
its own edit; the invitee's runs it when its mirror takes the
`PERSONAL_CALENDAR_EVENT_UPDATED`, so nothing new rides the wire. An
answer (or its withdrawal) sent before the move and delivered after it
names the old start and still lands on the moved one: for a one-off
event `SqliteCalendarRepo.upsert_rsvp` / `remove_rsvp` / `list_rsvps`
resolve any named occurrence to the start, the same rule as the space
repository. Who may answer is unchanged (the receiver rules of
`PERSONAL_CALENDAR_RSVP_*` above). A recurring series is not re-keyed —
its answers name dates of their own. Tests:
`tests/protocol/test_personal_calendar_invite_move_keeps_rsvps.py`.

### Covers from other households

A received event's `cover_url` (space events and personal-calendar
invites) is kept only when it is a local media reference
(`api/media/<name>`, verbatim); a third-party URL is stored as no cover,
so it never becomes an `<img src>` that leaks members' IPs.

The reference alone would 404 on every other household, so a space
event's cover **file** follows it over the space media outbox
(`SPACE_MEDIA_BLOB`, the path post pictures ride —
[media](./media.md)), to every member household on the paths that
outbox serves (paired and mesh). A member seated from an invite link
(v_80) gets a new or changed cover as a `media_refs` descriptor in its copy
of `SPACE_CALENDAR_EVENT_CREATED` / `_UPDATED` instead and fetches it from
its GFS media cache ([media](./media.md#space-media-via-the-gfs-cache-v_80)):

- **Live** — after `SPACE_CALENDAR_EVENT_CREATED` / `_UPDATED`, only
  when the cover is new or changed (an edit that keeps it sends no
  bytes). Cost per cover change: member households × one picture
  (a WebP ≤ 2560 px); a 200-household space with a 300 KB cover moves
  ~60 MB once, nothing on later edits.
- **Held for review** — a moderated create / edit sends its cover to the
  reviewer households with the submission, where it takes the submitter
  household's name (`sd-…`). Once approved, the host's own save sends it
  on as above. That save re-checks that the submitter may name the file
  (`services/media_ref_guard.py`): the held item counts as theirs while it
  is pending and while it is being released (approved, inside its review
  window), but only when no other row and no other person's item names the
  file, and for a submitter from another household only for the `sd-` copy
  their household delivered — a submission naming another space's file, a
  household photo, an album picture or an unreferenced file of the host's
  is still refused. Until then the held item keeps the file out of the
  orphan sweep.
- **Catch-up** — a household's first full §25.6 stream also queues the
  cover of every streamed event (incremental re-syncs ship no media).
  Since v_92 the host's `calendar` records also carry each event's RSVPs
  (`rsvps`, ≤ 500), so an RSVP a household missed — or its removal — heals
  on the host's daily full stream, last writer wins on `updated_at` (an
  RSVP newer than the host's read, `rsvps_at`, stays); never over this
  household's own people's RSVPs but for the organiser settling a request
  or a waitlist promotion ([sync.md](./sync.md#coverage--every-space-item-type)).
- The receiver accepts the file only when the event it is correlated to
  lives in that space and names it as its cover.

An event saved before this landed keeps its missing file on other
households until its cover changes (choosing the picture again is
enough) or the household's next full stream.

## Implementation

- `socialhome/services/calendar_service.py`,
  `schedule_poll_service.py`.
- `socialhome/services/federation_inbound/space_content.py` —
  `SPACE_CALENDAR_EVENT_*` and `SPACE_SCHEDULE_RESPONSE_UPDATED`.
- `socialhome/services/federation_inbound/personal_calendar.py` —
  `PERSONAL_CALENDAR_EVENT_*` and `PERSONAL_CALENDAR_RSVP_*`.
- `socialhome/repositories/calendar_repo.py`.
- `socialhome/federation/sync/space/exporters/calendar_deleted.py` and
  `receive_calendar.py` (`_persist_calendar_tombstones`) — the event tombstones.
- `socialhome/routes/calendar_routes.py`.

## Spec references

§13.8 (space calendar),
§13.8.5 (RSVPs),
§23.56 (AI-assisted imports).
