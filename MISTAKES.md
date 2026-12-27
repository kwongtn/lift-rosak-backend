# MISTAKES.md — rosak_backend Known Defects & Traps

> Catalog of defects, traps and cross-component gaps so future agents don't repeat them.
> Entries use **Problem** / **Root Cause** / **Fix** / **Prevention**. Entries sharing a root cause are
> one entry with a bullet per case; a range of dates in a title is replaced by the earliest date plus a
> note of recurrences. Fully historical fixes are one-liners under `## Fixed`. Earlier detail: `git log -p -- MISTAKES.md`.
> Dates are catalogue dates unless a fix commit is shown. `docs/APPS.md` § Known Defects & Traps is the compact index of open traps.

---

## Traps

### [2026-12-06] reporting: a note typed for the moderators could become public

**Problem**: On a team-marked unit with nothing open, the note box says only moderators see the note. If the unit was reported broken after the page loaded, the rider's "It works now" went onto that new issue with the note, public at once on an escalator and after the close on a lift.
**Root Cause**: `report_working` takes a claim sent without `issue_id` onto whatever issue is open, and kept its note.
**Fix**: A note sent without `issue_id` while an issue is open answers `CHANGED` and nothing is written. Tests: `reporting/test_fault_notes.py`.
**Prevention**: Who reads a note is what the writer's screen said. Where the write would file it elsewhere, refuse and let the writer choose again.

### [2026-12-06] operation: an OpenStreetMap station can carry another station's `ref`

**Problem**: In the sample extract the way named "KA05 Segambut" is tagged `ref=KA06` (Kepong), 3.4 km away. Matched by `ref` alone, a lift beside it would go to Kepong with no mark (found by review, before release).
**Root Cause**: `ref` was trusted whatever the name said.
**Fix**: `ref` stays first. When the name, without a leading code, is exactly another station and fits no `ref` station, the element belongs to both, so what is near it is ambiguous, and the import report lists it. It does not stand in for either station's stored position.
**Prevention**: Check outside identifiers against a second field before acting on them alone.

### [2026-12-06] rosak: DRF throttles trust a client's `X-Forwarded-For`

**Problem**: A throttle by address (`operation/equipment.csv`, 30 an hour) can be reset by sending a different `X-Forwarded-For` with each request. Not fixed.
**Root Cause**: With `REST_FRAMEWORK["NUM_PROXIES"]` unset, `BaseThrottle.get_ident` uses the whole header, and nginx appends the real address after whatever the client sent.
**Fix**: None yet. Set `NUM_PROXIES` to the number of proxies in front of the app once that is checked in production (too low a number puts every visitor in one budget).
**Prevention**: Never count on a DRF throttle to protect anything costly or sensitive while `NUM_PROXIES` is unset.

### [2026-12-06] tests: cachalot answers repeat queries inside a `TestCase`

**Problem**: A query-count test saw 4 queries for the first request and 2 for the second, with more rows in the second.
**Root Cause**: Cachalot keeps results for the whole of a transaction in memory, and `TestCase` runs each test in one, even where the cache backend is a dummy.
**Fix**: Count inside `cachalot.api.cachalot_disabled()` (`operation/test_equipment_download.py`).
**Prevention**: Any test that counts queries across two calls turns cachalot off.

### [2026-12-06] telegram_provider: a disabled or deleted account kept working through Telegram

**Problem**: A linked Telegram ID went on acting for its account after the Firebase account was disabled or deleted: `/spot`, `/delete`, `/link`, `/deletelink`, `/fav`, `/approve`, photo replies, `/verify` and `/unlink` found the account by `telegram_id` or code and asked nothing else.
**Root Cause**: A Telegram update carries no Firebase token, and nothing asked Firebase about the linked account.
**Fix**: `telegram_provider/accounts.py::account_enabled` (Firebase `get_user`, 5 s limit, every error refuses, no cache). Commands take their account from `handlers._sender_account`; `/verify`, `/unlink`, `media` and the moderator buttons check it too. Tests: `telegram_provider/test_account_check.py`.
**Prevention**: Any way in that acts for an account without that account's token must ask whether the account is still enabled, and refuse when it cannot tell.

### [2026-12-06] telegram_provider: gaps in the moderator buttons found by review

- Two redraws of one message could cross and leave the older text showing: `asset_alerts.draw` now queues another when the row's version moved on while it edited. A queued job that skips on "already drawn" also needs a way to hear that what is drawn is old.
- A passing failure of a tap's one-try redraw told the admin chat although a redraw was queued (`ping_admin=False` there). An alert belongs to the last try, not the first.
- A deleted message was edited again at each change and told the admin chat each time: "message to edit not found" now drops the row. Some provider errors are final: name them, do not retry or report them.
- `/unlink` for a deleted Firebase account said "try again later" for ever: the reply now says a site admin can unlink. A refusal that can be permanent needs a way out.

### [2026-12-06] reporting: taking a note back also took back its review

**Problem**: A writer could undo or "Remove my note" a flagged or hidden note: its flags left To review, and after an undo the same text could be sent again, shown and unflagged.
**Root Cause**: The review reads took live rows only (`is_removed=False`, `note_removed_at` null), and nothing tied a hide to the writer's next note.
**Fix**: `board.pending_flags()` keeps taken-back notes until `moderate_entry` decides them (the list also names hidden units and dismissed issues), and `faults._note_held` refuses new notes (`NOTE_HELD`) for `NOTE_HOLD_HOURS` after a hide, until a keep. Tests `reporting/test_fault_note_gap_fixes.py`.
**Prevention**: For every moderation state, check what each of the writer's own actions (undo, remove, resend) does to it: none may end a review.

### [2026-12-06] reporting: small note gaps found by review

- A replayed `clientKey` answered another kind of send: `addMyAssetNote` with the claim's key said `RECORDED` and saved no note. `faults._replay(note_on=...)` now checks what the earlier row was. An idempotency key lookup checks the operation, not only the key.
- A note of zero-width characters was stored and showed blank: `str.strip()` keeps Unicode format (Cf) characters. `notes.tidy` returns "" for whitespace and Cf only.
- The vote that closed an issue took no note: `note_targets` looked at open issues only. Check a "just did X" rule against the case where X ends the state it looks at.

### [2026-12-06] reporting: a blocked moderator kept the moderator-only reads

**Problem**: `User.is_blocked` stopped every equipment write, but `viewer_is_moderator` looked only at the `ASSET_MODERATOR` clearance, so a blocked moderator still read the moderator-only fields (`labelSeen`, `locationHint`, `needsReview`) and `canModerateAssets` stayed true.
**Root Cause**: The block was checked in the write services only.
**Fix**: `viewer_is_moderator` is false for a blocked account (`reporting/schema/scalars.py`), which also covers note texts, flags and `assetModerationQueue`; test `reporting/test_fault_graphql_notes.py`.
**Prevention**: A block covers reads that a clearance unlocks, not only writes: check both in one place.

### [2026-12-06] reporting: a null reporter is no longer proof of an automatic row

**Problem**: Equipment reports, votes and resolutions `PROTECT`ed their account, so an account that had ever reported could not be deleted. Just emptying the user would not do: a rider's claim with no writer reads as invalid, and treating all of them as one unknown rider would change "confirmed" and the tallies.
**Root Cause**: Rider identity was the user foreign key itself.
**Fix**: `SET_NULL` plus a random `unlinked_key` per account and station, set by a `pre_delete` receiver (`reporting/signals.py`, `faults.unlink_account`, migration `reporting/0006`); `board.load_entries` reads the key as the rider. The delete locks the account and then its units, because `load_entries` reads reports and votes in two queries and a write reading across the delete's commit would count one person twice. Check constraints refuse a rider's row left with neither. Tests: `reporting/test_unlink_account.py`.
**Prevention**: Wherever rows are compared by rider or called automatic, read `user_id or unlinked_key` (`reporter_id or unlinked_key`), never the foreign key alone. Delete no account until the app and every Celery worker run this code, and roll nothing back past `0006` once one has been deleted: older code cannot read its rows (reversing the migration is refused then).

### [2026-12-06] sentry, celery: the Telegram bot token left with errors, traces and worker logs

**Problem**:
- Sentry events carried the bot token in the frame locals of errors, in breadcrumb URLs and in transaction spans.
- The Celery worker, which logs at INFO, wrote it to its log with each Bot API request.

**Root Cause**: A Bot API URL holds the token (`.../bot<token>/<method>`), and so do python-telegram-bot's reprs. The scrubber in `rosak/sentry.py` matches key names only. The `httpx` logger was muted in `telegram_provider/handlers.py`, which only the web process imports.
**Fix**:
- `before_send` and `before_send_transaction` in `rosak/sentry.py` replace every token-shaped string in the whole event. Test: `rosak/tests/test_sentry_redaction.py`.
- `telegram_provider/apps.py` mutes `httpx` when it is imported. Test: `telegram_provider/test_httpx_log_level.py`.
**Prevention**: A secret that travels in a URL or a repr is matched by its value, not by a key name. Put a logging setting where every process runs it. Sentry logs and metrics do not pass through `before_send`: give them the same redaction before turning them on.

### [2026-12-06] sentry: a local backend forwarded browser events to the real project

**Problem**: `/sentry/` forwarded every envelope it was given. A production web build made with `BACKEND_URL=localhost` tunnels there, so local test events reached the Sentry project although the backend's own SDK is off under `DEBUG`.
**Root Cause**: The tunnel view had no `DEBUG` check.
**Fix**: Under `DEBUG` it answers 200 and forwards nothing (`rosak/custom_view.py`; `rosak/tests/test_sentry_tunnel.py`).
**Prevention**: A proxy to an outside service needs the same local off switch as the SDK it stands in for.

### [2026-12-05] common: an animated upload was screened on one frame

**Problem**: The NSFW classifier scores a single image, but an animated GIF, APNG or WebP was cleared on that score and published whole. A web video, which carries no MIME type, was sent to the classifier as an image too.
**Root Cause**: Screening trusted `metadata["mime_type"]`, which only Telegram staging records, to tell video from image, and never looked at the file.
**Fix**: `check_temporary_media_nsfw` opens the file with Pillow first and holds what is unreadable or has more than one frame, except MPO, a phone's JPEG whose extras viewers do not play (`common/tasks.py::_unscorable`; tests in `common/test_upload_screening.py`).
**Prevention**: A screen must cover everything that gets published, not a sample of it; when it cannot, hold. Check the file's content, not what the uploader's path says about it.

### [2026-12-05] reporting: a unit shown again by a rider sent no moderator alert

**Issue**: When a rider added a unit that exactly matched a hidden rider unit, the service showed the hidden unit again but sent no "Unit added by a rider" alert, although riders saw a unit appear (product spec 7.10). Had it been sent, the dedupe key `asset-alert:RIDER_ADDED_UNIT:<asset id>` (30 days) would have silenced it after the unit's first alert.
**Cause**: The alert was queued only when a row was created (`if added:`), and the alert carried no issue, so its key was per unit.
**Fix**: `_report_new_unit` queues `RIDER_ADDED_UNIT` after every successful add, with the issue the add opened; the task's key is then per issue (`reporting/services/faults.py`, `65e7349`).
**Prevention**: For an alert that can rightly recur on the same object, key its dedupe on the event (the issue), not on the object. Test the second occurrence through the real task and a fresh cache, as `ShownAgainAlertTests` does.

### [2026-12-05] Postgres: an advisory lock taken inside a rolled-back savepoint is released

**Problem**: The retract-all confirmation ran `retract_all_by_user(dry_run=True)` inside an outer `transaction.atomic()`, compared it with the page, then ran the real retraction, assuming the dry run's `pg_advisory_xact_lock`s stayed held. They did not: other writes could commit between the check and the retraction, which then did more than the page showed.
**Root Cause**: A nested `atomic()` is a savepoint; `transaction.set_rollback(True)` rolls it back, and Postgres releases every lock (advisory ones included) acquired after that savepoint. Checked on the dev database: held inside the savepoint, gone after `ROLLBACK TO SAVEPOINT`.
**Fix**: One run: `retract_all_by_user(pk, expected=digest)` compares its own result under its locks and rolls back (`RetractAllResult.changed`) when it differs (`reporting/services/faults.py`, `reporting/admin.py`). Test: `reporting/test_fault_fixes.py::RetractAllOnceTests`. (`e01135d`)
**Prevention**: Never rely on a lock taken in a savepoint that rolls back. Check and act in the same transaction, after the locks.

### [2026-12-05] reporting: writes read the clock or a row's unit before taking the unit's lock

**Problem**: (1) `now` was read before the advisory locks, so a write that waited dated its rows earlier than writes committed while it waited: a retract-all hold row could sort before a "works" and the issue closed (product spec 8.1 rule 8). (2) `retract` and `moderate_issue` read the entry's or issue's unit, then locked it; a merge committed meanwhile left them working on the deleted unit (an unprojected issue, or a dismissal row whose FK failed at commit). (3) Adding a unit reused a hidden unit found before its lock with `refresh_from_db()`, which raised `DoesNotExist` when a merge deleted it, and matched any hidden unit, not only unverified rider units.
**Root Cause**: State read outside the lock that protects it.
**Fix**: Writes that date entries read the clock after their last lock; `retract` and `moderate_issue` re-read the unit after locking and answer `CHANGED` if it moved; the hidden-unit reuse filters `source=RIDER, is_verified=False` and re-reads with that filter after its lock, adding a unit if it is gone. Tests: `reporting/test_fault_fixes.py` (`ClockAfterLocksTests`, `MovedWhileWaitingTests`, `HiddenUnitReuseTests`). (`e01135d`)
**Prevention**: In `faults.py`, anything decided from a row (its unit, its time) is read after the lock on that unit. Test a race by running the other write inside a patched `_lock`. One known exception, marked `shortcut:`: `retract_all_by_user` reads the account's units before locking them, and its only caller's digest check rolls back a run that a merge overtook.

### [2026-12-05] reporting: alert dedupe keys outlived what they guarded

**Problem**: A second "marked for review" after a moderator's review was silent for 30 days; a send that errored or was dead-lettered kept its key, so that alert (or the sweep summary's issues) was silent for 30 days too.
**Root Cause**: The key was claimed with `cache.add` before the send and never released, and the review key did not change with a review.
**Fix**: The `NEEDS_REVIEW` key carries `Issue.reviewed_at`; a failed send deletes its keys (`reporting/tasks.py::_release`). Tests: `reporting/test_fault_fixes.py` (`ReviewAlertAgainTests`, `FailedSendTests`). (`e01135d`)
**Prevention**: A dedupe key names everything that makes the message new, and is given back when the message did not go out.

### [2026-12-05] reporting: GraphQL fault reads re-ran the rules per field and kept stale entries across mutations

**Problem**: Every count field, `mySide` and `phases` re-ran `lifecycle.evaluate` (and `entries`/`myLastEntry` re-sorted), so aliases multiplied CPU (1.45 s measured for one anonymous query). Several fault mutations in one document shared the request's loaders, so a later result could show an entry an earlier one had loaded and the later one retracted.
**Root Cause**: Derived values computed in each resolver from the loader's list; loaders never cleared after a write.
**Fix**: `entries_loader` returns an `IssueLog` (`reporting/schema/loaders.py`) whose `evaluation`, `ordered` and `can_say` (the `viewerCanSay…` answers) are cached per issue per request; each mutation clears `entries_loader` and `viewer_claims_loader` after its write (`reporting/schema/mutations.py::_respond`). Tests: `reporting/test_fault_fixes.py` (`OneEvaluationPerRequestTests`, `SharedLoaderTests`). (`e01135d`)
**Prevention**: Derive once per loader key, not per field; a mutation clears the loaders its write makes stale.

### [2026-12-05] reporting: small rule gaps found by review

**Problem**: (1) Claim, undo, claim again on a team-marked unit sent a second claim (the 12-hour guard read live claims only). (2) A team mark set in Django admin on a hidden rider unit left it hidden. (3) "Unverified units" listed hidden withdrawn units. (4) The dismiss page said riders would see the issues as dismissed (dismissed issues are not public). (5) The sweep read the feature flag once per issue.
**Root Cause**: Each a missed case in new code.
**Fix**: (1) `Report.all_objects` in `faults._team_claim` and in the viewer-claims loader; (2) `AssetAdminForm.save` clears `is_hidden` when the status is `UNDER_MAINTENANCE`; (3) the filter adds `is_hidden=False`; (4) "Riders will no longer see them."; (5) one read per run. Tests: `reporting/test_fault_fixes.py` (`TeamClaimRepeatTests`, `TeamMarkOnHiddenUnitTests`, `AdminPageTests`, `SweepFlagTests`). (`e01135d`)
**Prevention**: Limits count undone entries; services and admin forms keep `is_hidden` consistent with the hide rule.

### [2026-12-05] celery: publishing can block for minutes when Valkey is unreachable

**Problem**: `task.delay()` / `apply_async()` with the default settings stayed blocked for more than 25 s (measured, then stopped) against a broker address that accepts and never answers, or that drops the SYN. In a request (an `on_commit` hook) that is a rider waiting.
**Root Cause**: `CELERY_BROKER_CONNECTION_TIMEOUT = 2` does not reach the Redis transport's sockets (kombu's redis `socket_connect_timeout` and `socket_timeout` stay `None`), and the default publish retry policy retries on top. `CELERY_BROKER_CONNECTION_MAX_RETRY` is not a Celery setting at all (the key is `broker_connection_max_retries`), so it is silently ignored.
**Fix**: The moderator alerts publish on their own connection: `app.connection_for_write(transport_options={"max_retries": 0, "socket_connect_timeout": 1, "socket_timeout": 1})` and `apply_async(..., connection=connection, retry=False)`, inside a try that logs the exception type only (`reporting/services/alerts.py::_publish`). Measured: at most 1.0 s. Tests: `reporting/test_fault_alerts.py` (`test_publishing_is_one_short_attempt`, `test_a_broker_error_is_swallowed_and_logged`). (`9ca84b3`) Not fixed globally.
**Prevention**: Any enqueue on a request path should do the same. Other enqueues still use the default path: the on-commit ones (`incident/services/incidents.py::_enqueue_push`, `common/signals.py`) and the X webhook's `incident/views.py::_enqueue_notification`, on a request X wants answered within 10 s.

### [2026-12-05] common: a Django admin action without `permissions` runs for view-only staff

**Problem**: "Unlink Telegram account" on the `UserAdmin` list declared no permission, so any staff user who could open the list could unlink any rider's Telegram account. Never released.
**Root Cause**: Django offers an action with no `permissions` to everyone who can see the changelist, view permission included.
**Fix**: `@admin.action(permissions=["change"])`. Test: `common/test_verification_code.py` (`test_action_is_only_offered_with_the_change_permission_on_users`). (`0fe05ff`)
**Prevention**: Give every admin action that writes an explicit `permissions=`, and test `get_actions` with a view-only staff user.

### [2026-12-05] operation: `Asset.officialid` was unique across the whole network

**Problem**: Two stations could not list units with the same operator tag ("L1", "E2"), although tags are only meaningful within a station: the second save failed on `operation_asset_unique_officialid`. Two blank IDs entered as `""` (rather than NULL) clashed too.
**Root Cause**: The constraint was `UniqueConstraint(fields=["officialid"])`, written when the column was meant as a global ID.
**Fix**: Migration `operation/0020_asset_fault_tracking` replaces it with a partial unique `(station, asset_type, officialid)` where `officialid` is neither NULL nor empty. No existing row can violate it (it is narrower). Tests: `operation/test_asset_faults.py` (`AssetColumnTests.test_officialid_is_unique_per_station_and_class`, `test_missing_officialids_never_clash`). (`74f74eb`)
**Prevention**: Scope a natural key to where it is unique in the world (here: one station, one class), and exclude NULL and `""` from a partial unique index on an optional text column.

### [2026-12-05] reporting: a soft-deletable model's default manager, relations and admin hide removed rows

**Problem**: `Report`, `Resolution` and (from migration `reporting/0002`) `Vote` are django-model-utils `SoftDeletableModel`s. Their default manager `objects` filters `is_removed=False`, and Django uses the default manager for reverse relations (`report.vote_set`), M2M managers (`resolution.reports`) and the admin. A retracted report linked to a resolution is missing from `resolution.reports.all()`; an admin list without an override never shows a retracted vote; a merge, combine or replay that reads through a relation silently drops retracted rows and the votes that point at them.
**Root Cause**: The soft-delete filter sits on the default manager, so every API built on it inherits the filter. `objects` is also deprecated by django-model-utils (a later release will include removed rows), so its meaning will change.
**Fix**: Read live rows with `available_objects`; read every row with `all_objects` or through the link table (`ReportResolution`). The reporting admin's `LockedAdminMixin.get_queryset` uses `all_objects`. Found by `reporting/test_asset_faults.py` (`MigrationOverOldRowsTests`). (`74f74eb`)
**Prevention**: In `reporting`, never read through `objects` or a relation where a removed row matters (merge, combine, retract-all, replay, limits, admin); name the manager explicitly.

### [2026-12-05] telegram_provider: the webhook accepted any request

**Problem**: `POST /telegram_provider/` logged and dispatched every body it received. Anyone who could reach the URL could send a made-up update and act as any linked rider whose numeric Telegram ID they knew, admin-only `/approve` included (it checks the Firebase claim of the linked account, not where the update came from).
**Root Cause**: The webhook was registered without Telegram's `secret_token`, and the view did not check `X-Telegram-Bot-Api-Secret-Token`. Startup set the webhook only when the URL changed, so a new secret could never reach Telegram anyway.
**Fix**: `TELEGRAM_WEBHOOK_SECRET`; `views.has_valid_secret` (`hmac.compare_digest` on bytes, before parsing or logging, 403 on mismatch); `TelegramInbound.authentication_classes = []`, so no DRF session or Basic authenticator runs first; `apps.register_webhook` sends the secret on every start with bounded retries, and a `TelegramError` never stops startup. Sentry's scrubber drops the header. Tests: `telegram_provider/test_webhook_and_verify.py` (`WebhookSecretTests`, including `test_the_secret_is_the_only_authentication`; `RegisterWebhookTests`, `StartupTests`, `SentryScrubberTests`). (`cde5799`) Until production sets the secret, unsigned requests are still accepted (marked `shortcut:` in `apps.register_webhook`).
**Prevention**: Every inbound webhook authenticates the sender before it parses, stores or acts (the X receiver's HMAC is the model). A DRF view that authenticates by its own secret sets `authentication_classes = []`, or the default authenticators run before it. A secret sent in a header must be on Sentry's denylist while `send_default_pii=True`.

### [2026-12-05] telegram_provider / common: `/verify` linking was weak

**Problem**: The handler never checked a code's age (the 1-minute expiry was applied only by the 10-minute sweep), codes came from `random.randint`, attempts were unlimited, a user could hold many live codes, the success reply was sent alongside the save (it could claim success when the save failed), it worked in group chats (the code is then visible to everyone there), it silently replaced an existing link, a non-digit code raised `ValueError` (`int()`), `int()` accepted non-ASCII digits, an edited `/verify` message crashed on `update.message` being `None`, and the nickname went into the HTML reply unescaped.
**Root Cause**: The handler trusted the code lookup alone and ran its writes and reply with `asyncio.gather`. No limit or chat-type check existed.
**Fix**: `handlers.verify` rewritten (expiry check, `[0-9]{6}`, cache-backed limits of 5 per ID and 60 overall per 15 minutes, private chats only, code claimed under a lock on the account, only `telegram_id` saved, reply last, refusals for either side already linked); `UserVerificationCode.issue_for_user` (one live code, `secrets`); `VERIFICATION_CODE_EXPIRE_MINUTES = 5`; `/unlink`; admin action "Unlink Telegram account". Tests: `telegram_provider/test_webhook_and_verify.py` (`VerifyHandlerTests`, `UnlinkHandlerTests`), `common/test_verification_code.py`. (`cde5799`)
**Prevention**: An account-linking step consumes its secret atomically, limits guesses before it checks, refuses to move an existing link, and replies only after the write commits.

### [2026-12-05] cache: `aincr` is not atomic and resets the expiry

**Problem**: A counter written with `await cache.aadd(...)` then `await cache.aincr(key)` loses concurrent counts, and every hit resets the expiry to the default timeout (300 s), so the window is not the one asked for.
**Root Cause**: Django 5.2's `BaseCache.aincr` is `aget` plus `aset` (with the default timeout), and `RedisCache` does not override it. Only the sync `incr` uses Redis `INCR`.
**Fix**: The `/verify` limiter calls the sync `cache.add` and `cache.incr` through `sync_to_async` (`handlers._count_verify_attempt`); `test_attempt_window_is_fifteen_minutes` pins the window. (`cde5799`)
**Prevention**: For counters, use the sync `incr` via `sync_to_async`, never `aincr`.

### [2026-12-05] common: clearing `User.telegram_id` in admin saves `""`, which is unique

**Problem**: Clearing the Telegram ID field in the `User` admin form stores `""`, not NULL, and the column is unique, so the second user cleared that way fails to save.
**Root Cause**: `TextField.formfield()` keeps `empty_value=""` even for a `null=True` column (`CharField.formfield()` does not).
**Fix**: _Form unchanged; use the action._ The `UserAdmin` action "Unlink Telegram account" sets NULL (`queryset.update`). `/verify` treats `""` as not linked. Test: `common/test_verification_code.py` (`UserAdminUnlinkTelegramTests`). (`cde5799`)
**Prevention**: For a nullable unique text column edited in admin, clear it with an action (or a form field with `empty_value=None`), never the plain form.

### [2026-12-05] common: uploads were published without screening

**Problem**: Every upload staged `PENDING` (every untrusted one except Telegram video, which was held) reached the public gallery unscreened. `check_temporary_media_nsfw` returned at `temp_media.status is not TemporaryMediaStatus.PENDING`: the column holds a plain string, never the enum member, so the identity test was always true and the classifier never ran (since `f7f5ed0`, August 2023). Independently, convert refused only `BLOCKED`, `TO_DELETE` and `INVALID_UPLOAD`, so the signal's own convert dispatch, the cleanup re-drive of `PENDING` and any other caller published a `PENDING` row. Had the classifier run, it would still have raced convert (the 2026-10-21 entry, merged here), had no timeout, and crashed or cleared on an answer without a usable score.
**Root Cause**: A deny-list in the publishing task instead of an allow-list; `is` used to compare a database value with an enum; moderation beside conversion instead of in front of it.
**Fix**: Convert publishes only `CLEARED` / `TRUSTED_CLEARED` / `OVERRIDE_CLEARED`; the signal sends untrusted `PENDING` rows to the classifier only; the classifier compares by value, times out after 30 s, holds (`AWAITING_REVIEW`) on any failure or unusable score and for a video it can recognise (`metadata["mime_type"]`), and writes its verdict only onto a row still `PENDING`; the beat task retries only the cleared statuses. Tests: `common/test_upload_screening.py`. (`adf32cc`)
**Prevention**: A publishing step takes an allow-list of statuses. Compare enum values with `==`. Any external verdict fails closed: test that every failure shape (exception, timeout, non-2xx, bad body, missing, bool, NaN, infinity) leaves no `Media` row.

### [2026-12-05] common / incident: anyone could attach photos to any incident

**Problem**: `POST /upload/` stored `related_id` as `calendar_incident_id` without checking that the incident existed, was not soft-deleted, or belonged to the uploader. Any signed-in user could attach photos to any incident. A wrong ID published the photo anyway: convert created the `Media` row, then the `CalendarIncidentMedia` insert failed, leaving a public unattached photo, and each retry added another. A spotting photo whose uploader was not the event's reporter behaved the same way (the `RuntimeError` came after `Media` was created).
**Root Cause**: No ownership or existence check at the upload edge; `Media` and its link were written in separate autocommitted statements.
**Fix**: The view answers 404 for a non-integer, missing or soft-deleted incident and stores nothing; an uploader who is neither the author nor an admin is staged `AWAITING_REVIEW` and answered `201 {"status": "AWAITING_REVIEW"}`. Convert locks the upload row, re-checks its status and the incident, and writes `Media`, the link and `TO_DELETE` in one transaction (`common.tasks._publish`); a gone incident sets `INVALID_UPLOAD`. (`adf32cc`)
**Prevention**: Validate the target and the caller's right to it at the edge. Write a public row and the row that makes it reachable in one transaction.

### [2026-12-05] incident: a bad station ID left a half-written line status report

**Problem**: `submitLineStatusReport` with a station ID that does not exist returned an error but kept the report row, with no stations. The web line status sheet triggered this because it sent `StationLine` IDs as station IDs.
**Root Cause**: `_create_line_status_report` writes the row and then the station links. Only the link-submission path wrapped the two in a transaction. The foreign key is deferred, so the failure appears when the second write commits, after the first already has.
**Fix**: `@transaction.atomic` on `_create_line_status_report`. Test: `incident/test_line_status_atomic.py`. (`4813be3`) A `StationLine` ID that happens to equal a `Station` ID still attaches the wrong station: that half is a web fix (rosak_firebase, `feat/asset-faults-phase0` branch).
**Prevention**: A helper that makes more than one write owns its transaction instead of relying on callers. A `TestCase` never reaches COMMIT, so a deferred foreign key does not fail at the write (Django checks it only at teardown, after the assertions): force the failure in the test. Avoid `TransactionTestCase` in the Django test tree, because its flush deletes the rows the data migrations seed.

### [2026-12-05] spotting / common: deleting a spotting left its photo public

**Problem**: Deleting a spotting (web `deleteEvent`, Telegram `/delete`, admin, or a cascade from its vehicle or reporter) dropped its `EventMedia` rows but kept the `Media` rows, so the photo stayed in `medias`, `media(id)`, `mediasGroupByPeriod` and the profile `mediaCount`. For an anonymous spotting the uploader gate then let go: it looked for an anonymous `EventMedia` row, found none, and named the reporter. Queued `TemporaryMedia` rows survived and were published later as unattached photos (the convert task published a photo whose event was gone, `# shortcut:` in `_publish`).
**Root Cause**: No delete path touched the photos or the queue; `EventMedia` simply cascaded. The uploader rule was keyed on the link that the deletion removes. Queryset and cascade deletes skip `Model.delete()`, so a model method would not have helped.
**Fix**: `Media.hidden_at` (migration `common/0023`); `common.signals.withdraw_spotting_photos` (`pre_delete` on `Event`, in the delete's transaction, a fixed number of queries per spotting) sets the spotting's uploads `TO_DELETE` (`keep_for_takedown` when a Discord copy exists with no `Media`), locks the event, deletes the `EventMedia` rows and hides the photos nothing else links to. Every public path excludes `hidden_media()`; a photo linked to nothing names its uploader only to that user and admins (`uploader_hidden_media()`). The convert task checks the event before it downloads or posts, then locks it and creates `Media` and `EventMedia` only while holding it; a gone event sets `TO_DELETE`. The download and the Discord post have timeouts (the Imgur write still has none). `MediaAdmin` shows, filters and clears `hidden_at`. Tests: `common/test_spotting_photo_delete.py`. (`d212f95`) Photos orphaned before the fix are not hidden automatically.
**Prevention**: When a parent row is deleted, decide in the same change what happens to everything public it carried, on every delete path (a `pre_delete` receiver covers queryset deletes and cascades). Hide rather than delete a row that holds the only reference to an outside copy. A privacy rule that depends on a link must also hold when the link is gone.

### [2026-12-05] telegram_provider: `/delete` crashed on the log row of a deleted spotting

**Problem**: Replying `/delete` to a `/spot` whose spotting was already deleted raised `AttributeError` (`'NoneType' object has no attribute 'auser_deletion'`, then again on `event.id` inside the error reply).
**Root Cause**: `TelegramSpottingEventLog.spotting_event` is `SET_NULL`, so the log row outlives the spotting; the lookup did not filter it out.
**Fix**: The lookup filters `spotting_event__isnull=False`, so the rider gets "No spotting entry found for this message." Test: `test_telegram_delete_of_a_log_whose_spotting_is_gone_says_not_found`. (`d212f95`)
**Prevention**: A lookup through a `SET_NULL` foreign key filters the NULL rows in the query.

### [2026-12-05] common: a spotting upload for a missing event answered 500

**Problem**: `POST /upload/` with `upload_type=SPOTTING_EVENT` and no `related_id`, a non-numeric one, or the id of a missing (for example just deleted) spotting raised `KeyError`, `ValueError` or `DoesNotExist`: a 500.
**Root Cause**: The spotting branch read `data["related_id"]` and called `Event.objects.aget` unguarded; the incident branch had been fixed the same day, this one had not.
**Fix**: The branch parses the id with `parse_int_id`, answers 404 when no event matches and stores the event id as an integer. Test: `test_an_upload_for_no_live_spotting_is_404_and_stores_nothing`. (`d212f95`)
**Prevention**: Every `related_id` branch of `GenericUpload` resolves its target with `filter(...).afirst()` and answers 404, never `aget`.

### [2026-12-05] telegram_provider: any photo in a line chat attached to the sender's latest spotting

**Problem**: The `media` handler staged every photo, video, animation or image document a linked rider sent in a line chat and attached it to that rider's most recent spotting on the line, whatever the photo showed and whenever it was sent. An unlinked sender got a `/verify` prompt for every photo. With uploads off, the reply promised the photo "will be published once uploads are re-enabled", though screening still decides that.
**Root Cause**: The handler had no way to know which spotting a photo documents, so it guessed. A line chat carries everyone's media, so the guess picked up photos that were never meant for the site.
**Fix**: Media attaches only as a reply to the sender's own `/spot` in the same chat, and to that spotting. No sender or no reply returns before any query; otherwise one `TelegramSpottingEventLog` lookup (replied-to message id, this chat id, spotting not deleted, reporter linked to the sender). No match stages nothing and replies and reacts to nothing, for every kind, before the unsupported-type and no-line replies and before any download. The uploads-paused reply no longer promises publication. `/help_spotting` explains the reply rule. Tests: `telegram_provider/test_media_reply.py`; `MediaHandlerTests` now stubs the log lookup. (`f3674fa`)
**Prevention**: A handler that turns a chat message into public content binds it to an explicit target the sender chose (a reply, an id), never to "the latest". Ignore everything else silently in a shared chat. A user-facing reply promises only what the code guarantees.

### [2026-12-05] telegram_provider: `/spot` and `/link` could bind their provenance to another chat's message

**Problem**: `/spot` and `/link` found their own `TelegramLogs` row by `payload.message.message_id` alone and took the newest. Telegram message ids are unique only per chat, so when another chat logged the same id later, the spotting or link was bound to that chat's message, and `/delete`, `/deletelink` and the new media reply rule (all chat-scoped) could not find it.
**Root Cause**: The provenance lookup was written before more than one line chat existed; `/delete` had the chat filter, the writers did not.
**Fix**: Both lookups also filter `payload.message.chat.id` on the update's chat. Tests: `ProvenanceIsChatScopedTests` in `telegram_provider/test_media_reply.py`. (`f3674fa`)
**Prevention**: Every lookup by Telegram message id filters the chat id too.

### [2026-12-05] rosak / common: the RapidAPI key could reach Sentry

**Problem**: A classifier network error is logged with `logger.exception`, so Sentry receives the frame locals of the task and of `requests`, where `headers` holds `X-RapidAPI-Key`.
**Root Cause**: The `EventScrubber` in `rosak/sentry.py` was not recursive, and it matches key names only: `headers` is not a denied name, so the dict inside it was sent as is. `x-rapidapi-key` and `secret_token` were not on the denylist either.
**Fix**: The scrubber is `recursive=True` and denies `x-rapidapi-key` and `secret_token`, on top of Sentry's defaults and the webhook header; `send_default_pii` is unchanged. Test: `SentryScrubberTests.test_frame_locals_are_scrubbed_at_any_depth`. (`c938eab`)
**Prevention**: Treat every `logger.exception` as a Sentry upload of the frame locals. When a secret is passed around under a new name, add the name to the denylist.

### [2026-12-05] common: a lost screening task left an upload PENDING for good

**Problem**: An untrusted upload is screened by one task queued on commit. If that task is lost (broker restart, killed worker), the row stays `PENDING`, nothing re-drives it and nothing says so.
**Root Cause**: The cleanup never re-drives `PENDING` on purpose: the old backlog of `PENDING` rows was never meant to be screened by this path, and nothing told a lost task's row from that backlog.
**Fix**: The post_save signal marks the rows it queues for screening (`metadata["screening_queued"]`). The minute cleanup queues screening again for a marked `PENDING` row unchanged for 5 minutes, after a conditional update that bumps `fail_count` and `modified`, so at most every 5 minutes and at most 5 times. Unmarked rows are never re-driven. Tests: `LostScreeningIsRequeuedTests` in `common/test_upload_screening.py`. (`c938eab`)
**Prevention**: A task queued once on commit needs a recovery path, and a marker that limits recovery to rows the new code queued.

### [2026-12-05] common: a released upload could be posted to Discord twice

**Problem**: Telegram `/approve` sets `OVERRIDE_CLEARED` and queues convert at once, and the minute cleanup also queued convert for every `OVERRIDE_CLEARED` row at once. Two overlapping runs both saw `uploaded_discord=False` and both posted.
**Root Cause**: The cleanup's 5-minute `modified` guard, which skips a row whose task may still be running, was left off `OVERRIDE_CLEARED` so that an admin release would go at once.
**Fix**: The guard covers every publishable status. `/approve` and a Django admin release both save the row, which sets `modified`. An admin release is now converted by the cleanup 5 to 6 minutes later. Tests: `ReleaseIsConvertedOnceTests`; `TemporaryMediaAdminTests.test_an_admin_releases_a_held_upload` and two cleanup tests in `common/tests.py` now age the release first. (`c938eab`)
**Prevention**: A retry loop skips every row that another path may have just queued. A path that changes such a row saves it, so `modified` moves.

### [2026-10-24] incident / common: an aware client datetime never equals a stored naive one, and the operator CLI read UTC days

**Problem**: A sweep that anchors every timing to Kuala Lumpur time (`USE_TZ = False`, `TIME_ZONE = "Asia/Kuala_Lumpur"`) found four backend defects:

- `replace_chronologies` silently dropped `PENDING_DELETION` and `PENDING_APPROVAL` from every chronology that had a time. The web console posted chronology times as `...Z` (aware UTC) until rosak_firebase `f853bb67` (stale bundles and other clients still can) and the DB reads back naive KL, so the identity key `(indicator, datetime, source_url, content)` never matched and the recreated row took the parent's status. An admin re-saving a LIVE incident cancelled a pending deletion request without a word. The existing test passed because its chronology had `datetime=None`.
- `ingest_official_posts` and `export_official_posts` read `--since` / `--until` as UTC days (documented and test-pinned). `--since 2026-09-01` started at 08:00 KL, so a post at 03:00 KL that day was left out, and `--until D` ran into the next KL morning.
- `get_trends(end=date.today())` evaluated its default once at import, so a process that outlived midnight kept ending on the old day. Latent: every caller passes `end`.
- The `CalendarIncidentHistoryEntryScalar.timestamp` docstring said UTC. The value is naive KL, and the docstring invited a second +08:00 shift.

**Root Cause**: `USE_TZ = False` makes naive KL the storage frame by convention, while Strawberry's `DateTime` scalar parses `...Z` to aware UTC. Python raises nothing for `naive == aware`: it is `False` and the hashes differ, so a key built from one never finds the other. The CLI bounds were written as UTC calendar days as if the project had no zone. A default argument is evaluated when the function is defined.
**Fix**: `shared.naive_kl` converts an aware value to naive KL once, at the resolver boundary (`write_from_input`, `chronology_write_from_input`), so both sides of the key share one frame. The stored instant is unchanged. The command bounds are `ZoneInfo(settings.TIME_ZONE)` days, and `fetch_user_posts` converts them to UTC for the X API. `get_trends` resolves `end` per call. The docstring says naive KL. Tests: `incident/tests_datetime_frame.py` (a `Z`, `+08:00` and naive resave of both pending states), the KL window tests in `incident/tests.py`, and `TestDateUtilities.test_get_trends_end_defaults_to_today_at_call_time`.
**Prevention**: Never compare, hash or key a client datetime against a stored one before both are in one frame. Convert once at the boundary, and test with a `...Z` input, because a fixture with naive values or `None` hides the bug. A date typed by an operator is a KL calendar day, sent to a UTC-only API as UTC. Never put `date.today()` or `datetime.now()` in a default argument. Found but not changed: `/spot` files the KL calendar date while `/spotting_today` defaults to the 03:00 service day (a policy question), and `EventFilter.spotted` (`spotting/schema/filters.py`) names no `Event` field, so that filter always fails.

### [2026-10-24] tests: rows made "minutes ago" fall outside the current service day for a few minutes after 03:00

**Problem**: A new test of `publicSocialMediaLinks(currentServiceDayOnly: true)` failed when the suite ran at 03:01 and would pass at any other time. Its two "today" rows were created one and two minutes before `now`, and the older one sat before the 03:00 service-day start, so the window dropped it (`1 != 2`).
**Root Cause**: `service_day_start(now)` rolls over at 03:00, not at midnight, so for the first minutes after 03:00 "a minute ago" is still the previous service day. A fixture built from `now - timedelta(minutes=n)` lies inside the window only when `n` is smaller than the minutes since the rollover.
**Fix**: The "today" rows of `PublicFeedAutomatedOnlyTests.test_it_composes_with_the_current_service_day_window` sit at the test's own clock reading (`17a23fb`).
**Prevention**: In a test of `currentServiceDayOnly`, `service_day_start` or any other 03:00 rollover, create "today" rows at `now` (or pin `timezone.now`), never at `now - timedelta(...)`. If a window test fails only between 03:00 and 03:05, suspect the fixture before the code.

### [2026-10-22] operation: a declarative nested filter field looks up its relation by the Python field name

**Problem**: `StationFilter.stationLine` failed on every query that used it, with `Unsupported lookup 'station_line__display_name__icontains'`. That covered the root `stations(filters: {stationLine: ...})` and `calendarIncidents(filters: {stations: {stationLine: ...}})`. The input type was in the schema, so a client could send it. No test did.
**Root Cause**: A declarative nested field (`station_line: Optional["StationLineFilter"]`) filters on the relation named after the Python attribute. The GraphQL name plays no part. `Station` has no `station_line` relation. Django names the reverse relation of `StationLine.station` `stationline`.
**Fix**: `StationFilter.station_line` is a `filter_field` that runs `process_filters(value, queryset, info, f"{prefix}stationline__")`. The public input name and type are unchanged, and the field moves after `DISTINCT` in the SDL (`b8a56ab`, mypy ignore in `b917479`). Tests: `test_stations_filter_by_nested_station_line` (root query) and the `stationLine` cases of `CalendarIncidentWindowAndTagFilterTests`.
**Prevention**: Send every new nested filter input through GraphQL in a test, because the SDL proves nothing about the lookup. Before declaring a nested filter field, check that its Python name is the relation name Django uses (`Model._meta.get_fields()`). If it is not, write a `filter_field` with the real prefix.

### [2026-10-22] incident: a nested filter on a to-many relation joins, ignores prefixes and breaks NOT

**Problem**: Using one model's filter inside another model's filter went wrong in four ways:

- A declarative nested filter joins, so a row repeats once per matching related row. On the dev DB `calendarIncidents(filters: {lines: {displayName: {iContains: "LRT"}}})` returned 173 rows for 138 incidents, and `stations: {line: {id: "4"}}` returned 109 rows for 69 incidents.
- Running the nested filter on the incident queryset with a prefix (`process_filters(value, queryset, info, "stations__")`) breaks every `filter_field` inside it. A `filter_field` ignores the prefix and builds its lookup on the queryset's own model. `stations: {location: {...}}` failed with `Cannot resolve keyword 'location' into field`.
- A `pk IN` subquery built from the related model's reverse accessor (`values("incidents")`) holds NULL for related rows with no incident. `NOT (pk IN (..., NULL))` is never true, so `NOT: {lines: ...}` would drop every row.
- The root-level nested filters still join. `stations(filters: {line: ...})`, `stations(filters: {stationLine: ...})` and `assets(filters: {station: ...})` return a station once per matching row (dev: 264 rows for 198 stations) unless the client sends `DISTINCT: true`.

**Root Cause**: strawberry-django applies a nested filter as a join on the outer queryset. A custom `filter_field` takes its model from the queryset, not from the prefix. SQL `NOT IN` is false when the list holds a NULL.
**Fix**: `_tagged_with` in `incident/schema/filters.py` runs the nested filter on `Line` or `Station` itself with no prefix. It then matches incidents with `pk IN` over the many-to-many through table (`CalendarIncident_lines`, `CalendarIncident_stations`), whose columns are never NULL (`4d30b6b`). An empty nested filter is no filter. The root-level filters are unchanged. Tests cover `location`, `stationLine`, an incident with two matching rows, `NOT`, null and `{}`.
**Prevention**: Give a nested filter on a to-many relation the `pk IN` shape, built from the related model and its through table. Test two matching related rows, a `filter_field` inside the nested type, and `NOT`. Use `CalendarIncident.lines` and `.stations`, never the unused `Line.calendar_incidents` table (see the 2026-08-24 entry on the duplicate join tables).

### [2026-10-22] incident: `calendarIncidents` has no status gate, so anonymous callers see drafts

**Problem**: The root `calendarIncidents` returns every incident that is not soft-deleted, whatever its `status`, to anonymous callers. That includes `DRAFT` revisions of a `LIVE` incident (`parent_incident` set), `PENDING_APPROVAL` rows and `REJECTED` rows. A work package assumed "only `LIVE`, as before". That was never true. The new `activeNow` and `upcomingWithinDays` filters would have put drafts on the Rider board unless each client sent `status: LIVE`.
**Root Cause**: The query has no gate, and `CalendarIncidentFilter` had no `status` input. The insiden calendar depends on this: it shows drafts and tags them.
**Fix**: _Opt in, root still open._ `CalendarIncidentFilter.status` is an exact match on `CalendarIncidentStatus` (`07c8289`). A server-side gate would break the insiden calendar, so the root is unchanged. A surface that must show only moderator-approved notices sends `status: LIVE`.
**Prevention**: Do not assume a `calendarIncidents` filter narrows by status. The dev DB cannot confirm any of this: all 280 incidents are `DRAFT` and historical, so `status: LIVE`, `activeNow: true` and `upcomingWithinDays` return nothing there. Test in the test DB with a frozen clock (`patch("incident.schema.filters.timezone.now")`, which patches `django.utils.timezone.now` for the whole block).

### [2026-10-22] rosak: a schema change fails the full suite until the SDL snapshot is regenerated in the same commit

**Problem**: All five packages changed the GraphQL schema. The coupling to `rosak/tests/snapshots/schema.graphql` is easy to miss, and one work-package brief did not mention it. `test_schema_snapshot_matches_committed_baseline` fails until the file equals `str(schema)`. Two cases surprise people:

- Turning a declarative filter field into a `filter_field` moves it after `AND`, `OR`, `NOT` and `DISTINCT` in the printed SDL. The name and type are unchanged, but the snapshot differs (`stationLine`, `b8a56ab`). A pure reorder is not a breaking change.
- A removed or retyped field is breaking by graphql-core's definition. `test_no_breaking_changes_detected` compares the live schema with the SDL committed at `HEAD` and fails until the change is named in `EXPECTED_ACCEPTED_BREAKING_CHANGES` and the pinned count is raised (17 entries now). An added input field needs no entry.

**Root Cause**: The snapshot is a second copy of the schema that a person must refresh, and the failure shows only in the full suite. The printed order is the declarative fields, then `AND`, `OR`, `NOT` and `DISTINCT`, then the `filter_field` methods.
**Fix**: Each package regenerated the file in the same commit as its schema change. Generate it in the container and write it from the host shell, so the file keeps your ownership: `docker compose exec -T app python -c 'import os, django; os.environ.setdefault("DJANGO_SETTINGS_MODULE", "rosak.settings"); django.setup(); from rosak.schema import schema; print(str(schema))' 2>/dev/null > new.graphql`. Diff `new.graphql` against the snapshot, then copy it over `rosak/tests/snapshots/schema.graphql`. Stderr carries a Telegram warning, so drop it.
**Prevention**: Put the regenerate step in every schema work package and read the diff. A removal is a decision that needs an allowlist entry and a reason in `rosak/tests/test_schema_snapshot.py` (see the `Asset.stations` entry below). Earlier occurrence: 2026-09-12, under Fixed.

### [2026-10-22] operation: converting a `choices=` field to `TextChoicesField` turns bad rows into read-time crashes

**Problem**: `Asset.status` was a `CharField(choices=...)`, which stores anything. A `TextChoicesField` raises `ValidationError` on save and on every read of a value outside the enum, and it reads `""` as `None`. The conversion migration is an `AlterField` with no SQL change, so a production row such as `ACTIVE`, or a blank one, would crash each request that loads it (`assets`, `stations { assets }`, the admin list), and a blank would fail `AssetStatus!`. A test fixture hit the same wall: `reporting/tests.py` stored `status="ACTIVE"`.
**Root Cause**: `django-choices-field` validates on read and `CharField` does not. A migration that changes no SQL says nothing about the rows it makes unreadable. The dev DB has no assets, so it could not show the problem. `HistoricalAsset` uses the same field, so its rows count too.
**Fix**: Migration `0019` begins with a reversible `RunPython` guard. It reads `Asset` and `HistoricalAsset` through the models as they stood at `0018`, where `status` is a plain `CharField`, and raises `ValueError` naming each table, the bad values and their counts. It rewrites nothing. It spells the allowed values out, so a later enum rename cannot change what the migration accepts (`3b2b949`). It ran for real on a throwaway Postgres database: it failed while bad rows existed and applied after they were fixed. `0019` was edited in place, although applied migrations are never edited, because it had never left the branch and the guard changes no schema state. If `0019` is deployed from a commit that predates the guard, the guard needs its own migration. On deploy, `SELECT status, count(*) FROM operation_asset GROUP BY status;` shows the rows the guard would refuse.
**Prevention**: Before converting a choices field, check production data and grep the fixtures for values outside the enum. Put the check in a `RunPython` that runs before the `AlterField` and reads through the historical models, because the new field would raise on the very rows you look for. To unit-test such a function without migrating the test database, take the apps from `MigrationLoader(None).project_state(("operation", "0018_line_telegram_channel_id_not_unique")).apps` and write the bad rows with raw SQL, because the live model refuses to store them. Build that state inside the test: attributes set in `setUpTestData` are deep-copied per test. Pinned by `AssetStatusMigrationGuardTests`.

### [2026-10-22] incident: history bucketing reads the stored clock as local time and needs an exclusive day end

**Problem**: Two traps in `incident/services/line_status.py`:

- `bucket_hourly` and `bucket_week_profile` read the hour and the weekday straight from `created`. That is correct because `created` is naive Kuala Lumpur time (`USE_TZ = False`). If `USE_TZ` is turned on, every slot shifts silently.
- `bucket_hourly` had no upper bound at `day_start + 24h`. That was harmless while a window ended at now. Once `daysAgo` reads a whole past day, a report at exactly the next service day's first instant landed in the hour map, made the day look non-empty, matched none of the 24 slots and produced 24 empty buckets instead of `[]`.

**Root Cause**: `USE_TZ = False` makes the storage frame a convention, so nothing raises when code relies on it (see the 2026-09-26 entry). A bucketing function that clips only at "now" has an open upper edge that a past day exposes.
**Fix**: The read uses `created__lt` for the day end, and `bucket_hourly` ignores an entry at or after `day_start + 24h` (`19db35f`). `DaysAgoHistoryTests.test_bucket_hourly_ignores_the_instant_the_next_service_day_opens` pins it. `WeekProfileBucketingTests.test_use_tz_stays_off_because_slots_read_the_stored_clock_as_local` fails if `USE_TZ` is turned on (`4e1686c`).
**Prevention**: If `USE_TZ` ever flips, localise in both bucketing functions before anything else. Give every window an exclusive end that the query and the pure function agree on, and test the instant that opens the next window.

### [2026-10-22] incident: `raise_service_error` is annotated `-> None`, so a helper that ends in it lacks a return

**Problem**: A value-returning helper that ends in `except IncidentServiceError as exc: raise_service_error(exc)` fails mypy with `Missing return statement`.
**Root Cause**: `raise_service_error` (`incident/schema/mutations/shared.py`) always raises `GraphQLError`, but it is annotated `-> None`, not `-> NoReturn`, so mypy thinks it returns.
**Fix**: In a value-returning helper, raise `GraphQLError` directly, as `_numeric_line_id` does (`5f94ae8`). The annotation is unchanged.
**Prevention**: Call `raise_service_error` only where code after it may be reachable, or raise directly. Annotating it `NoReturn` would fix every caller at once and is not done.

### [2026-10-22] incident: `send_each_for_multicast` reports an FCM outage per token instead of raising

**Problem**: The push task had `autoretry_for=(FirebaseError,)`, and its test mocked `send_each_for_multicast` to raise. On a real outage (503, no connection, 500, 429 or a timeout) the library raises nothing. It returns one `SendResponse` per token, each holding the error. The service counted those as "kept", logged one warning and returned 0. The retry never ran. The cooldown stayed claimed for 30 minutes, which also muted the next MAJOR incident on that line.
**Root Cause**: In `firebase_admin` 7.7, `send_each` catches every `requests` exception per message and returns it. It raises `UnknownError` only when its thread pool fails. A test that mocks a raise passes while the bug is present.
**Fix**: After each chunk, the service raises `exceptions.UnavailableError` when nothing in the chunk was delivered and a response holds one of `TRANSIENT_ERRORS` (`UnavailableError`, `InternalError`, `ResourceExhaustedError`, `DeadlineExceededError`). Any raise first deletes this run's cooldown claims, so each Celery retry finds the keys free (`4d66938`). `INVALID_ARGUMENT` can mean a bad token or a bad payload. A token is deleted for it only when another message in the same chunk was delivered, because every message in a chunk has one payload. A failure beside a delivered message is logged, not retried, and a retry after a multi-chunk send re-sends chunks that already went out. Both limits carry a `# shortcut:` comment in `push.py`. The retry test returns per-token `UnavailableError` responses (no raise) through `notify_push_subscribers.apply()` and asserts four sends and released claims.
**Prevention**: Read what the library returns before trusting `autoretry_for`, and mock that shape. Release a cooldown claimed with `cache.add` on every failure path, or each retry finds the key taken and sends nothing. Test a retry with `task.apply()`: eager mode runs the retries synchronously, while calling the task directly re-raises without retrying. Queue the task with a lambda or a `def` under `transaction.on_commit(..., robust=True)`, because its error path logs `__qualname__` and a `functools.partial` has none.

### [2026-10-22] incident: `registerPushToken` meets three database behaviours at its trust boundary

**Problem**: Any logged-in user can call `registerPushToken`, so its limits decide how far the table, and every later fan-out, can grow. Three behaviours shaped them:

- The unique btree index on `PushSubscription.token` refuses a row over 2704 bytes with a raw `OperationalError` (`index row size N exceeds btree version 4 maximum 2704`), which reaches the client as a server error. The specified 4096-character cap could never be stored.
- `update_or_create` writes the auto-updated fields, and `TimeStampedModel.save` adds `modified`, so `modified` changes on every re-register.
- Django 5.2 drops an integer past the bigint range from a `pk__in` list without an error, so such a line id shows up as missing, not as a `DataError`.

**Root Cause**: Postgres caps an indexed value by size, not by the length a form allows. `modified` is stamped on every save. The ORM prunes IN members that no row can match.
**Fix**: A token is 1 to 2048 ASCII characters (`MAX_TOKEN_LENGTH`; ASCII keeps characters equal to bytes, and FCM web tokens are about 150 to 200 characters). Each account keeps at most 20 tokens (`MAX_TOKENS_PER_USER`): registering past that deletes the account's least recently registered ones, ordered by `-modified, -pk`, so the `modified` bump is what keeps a live browser's row. `lineIds` holds at most 100 distinct ids (`MAX_LINE_IDS`), and an out-of-range id is reported as an unknown line (`4d66938`). Tests: `test_register_stores_a_max_length_token_under_the_unique_index`, `test_registering_past_the_per_user_cap_evicts_the_stalest_token`, `test_register_rejects_unknown_or_non_numeric_line_ids`.
**Prevention**: Cap an indexed text column in bytes at the trust boundary, and test with random characters, because repeated characters compress and hide the limit. Bound what one account can register. Do not expect an id filter to raise for a value the column cannot hold.

### [2026-10-22] incident: `calendarIncidentsBySeverityCount` MONTH was a running total, and DAY fails at 278 days

**Problem**: Two defects in one resolver:

- `MONTH` compared month numbers with no year bound, so every row was a running total that reset each January. It counted every status. It also left out incidents that start in the window and end after it, and months after today. A test with one incident per status saw `5` for a February where only the `LIVE` one, `1`, should count.
- `DAY` builds six conditional aggregates per day (three severities, long and short term). Postgres refuses more than 1,664 select-list entries, so a window of 278 days or more with at least one matching incident fails with a `GraphQLError` (`target lists can have at most 1664 entries`). `DAY` also leaves out an incident that ends after `endDate`.

**Root Cause**: `MONTH` compared per-month numbers instead of grouping. `DAY` pays one aggregate per bucket, so the statement grows with the range.
**Fix**: _MONTH fixed, DAY open._ `MONTH` is one `GROUP BY` on the (year, month) of `start_datetime` and the severity, over `LIVE` incidents that started in `[startDate, endDate]`, so each incident counts once, in its start month (`9832a3d`). The bounds are exact dates, so a bound inside a month gives that month a partial count (`1e72161`). `DAY` only gained the `LIVE` filter. Tests: `TestSeverityCountBuckets` (five tests, which fail on the old code). For long ranges use `MONTH`. A `GROUP BY` rewrite of `DAY` is not done.
**Prevention**: Bucket with one `GROUP BY` on the bucket key, never with one aggregate per bucket, and filter `status` once. Test a window across a year boundary, every non-`LIVE` status and an incident that spans months. The dev DB has no `LIVE` incidents, so the aggregate returns `[]` there. Verify in the test DB. No frontend code calls the aggregate yet, so the new `MONTH` meaning is unconfirmed.

### [2026-10-22] common: offset paging over a non-unique sort key skips and repeats rows

**Problem**: Paging `medias` ordered by `created` skipped some photos and repeated others. Photos tie on `created` (26 pairs on the dev DB share a millisecond), and Postgres may order a tie differently for each `LIMIT`/`OFFSET`. A walk of the dev feed at 24 per page returned 2,439 rows with only 2,438 distinct ids. `EventOrder` (the `events` list in `spotting`, offset pagination, keys `id`, `spotting_date` and `created`) has the same defect and is not fixed. On the dev DB, 50-row pages over the first 3,000 events ordered by `spotting_date DESC` returned 3,000 rows with 2,486 distinct ids, and 521 ids of the canonical first 3,000 never appeared. The same walk ordered by `created DESC` returned 3,000 distinct ids, so `created` ties are rare on that data, but nothing prevents them. The web app pages `events` by both keys with `pagination: { limit, offset }`. `spotting.queries.ts` sends `order: { spottingDate: DESC }`, and `profile.queries.ts` sends `order: { created: DESC }`. Only the `spottingDate` listing is measured to skip and repeat rows.
**Root Cause**: Offset paging is stable only over a total order, and neither `created` nor `spotting_date` is unique. In strawberry-django an `order` argument replaces whatever ordering the type's `get_queryset` set. A tie-break placed only in `get_queryset` therefore vanishes whenever a client sends `order`.
**Fix**: _medias fixed, events open._ `MediaOrder.order`, an object-level order method, calls `process_order(..., skip_object_order_method=True)` and appends `pk`. `MediaType.get_queryset` orders a feed with no `order` argument by `pk` (`7a02ef4`). The public `MediaOrder` input and the schema are unchanged. After the fix the dev walk returned 2,439 distinct ids under three order variants. A feed with no `order` is stable but meaningless, because the `Media` pk is a random UUID. The method uses strawberry-django internals (`process_order`, `skip_object_order_method`, `OrderSequence`), so `pyproject.toml` pins `strawberry-graphql-django` to `>=0.82.1,<0.83.0` and says why (`e5db865`). `MediasFeedPagingTests` is the guard: run it first when moving that range. A custom connection class would be cleaner, but `test_connection_total_count_field` pins `CommonScalars.medias` to `DjangoListConnection[MediaType]`.
**Prevention**: Every offset-paginated list with a non-unique order key needs a unique final key in its order type. Apply the `MediaOrder.order` pattern to `EventOrder`, ideally as one shared helper. `calendarIncidents` is unpaginated and not affected. Test by walking the feed at several page sizes with tied rows and comparing the distinct count.

### [2026-10-22] operation: plural list fields over a single foreign key fail for every row

**Problem**: `Asset.stations: List[Station]` was in the schema, but the model has one foreign key, `station`. Selecting `stations` failed for every asset with `'Asset' object has no attribute 'stations'`. `StationLine.stations` and `StationLine.lines` have the same defect, over the single `station` and `line` foreign keys, and are not fixed.
**Root Cause**: The scalar fields were declared plural by copy, and nothing selected them. No test did, no client did, and the dev DB has no assets.
**Fix**: _Asset fixed, StationLine open._ `Asset.station: Station!` replaces `stations`. The optimizer joins it, so the query count does not grow with the number of assets (`6ac24b8`). Removing a field is a breaking schema change, so `Asset.stations was removed.` is named in `EXPECTED_ACCEPTED_BREAKING_CHANGES` (16 entries now, `EXPECTED_ACCEPTED_BREAKING_CHANGE_COUNT = 16`), and a live-schema pin asserts that `Asset` has `station` and no `stations`. The snapshot is regenerated. An alias was rejected because it would keep a field that can only fail. The web app never selected `Asset.stations`: it reads `Line.stations[].assets`, which is `Station.assets`.
**Prevention**: Select a new plural field in a test before building on it. Before removing a field, grep `rosak_firebase/src` and the `wt/*` worktrees for its name. Fixing `StationLine.stations` and `StationLine.lines` is a breaking change of the same kind: `station: Station!` and `line: Line!`, plus allowlist entries. The web app selects neither.

### [2026-10-21] common: the admin claim is a live Firebase call on every anonymous-gated view

**Problem**: `spotting.schema.resolvers.viewer_is_owner_or_admin` backs every anonymous-spotting gate: the profile list and figures, `EventScalar.location`, a photo's `uploader` and `mediaCount`. For a logged-in viewer who is not the row's owner it asks `is_admin_from_user_loader`, which calls `auth.get_user` (a network call, about 100 to 300 ms) once per request; before the profile gate a profile view made no such call. `has_admin_claim` itself still catches only `UserNotFoundError`, but the loader now catches `FirebaseError` (quota, network, unavailable), logs a warning and treats the viewer as non-admin, so an outage no longer fails the profile's figures or `uploader` of a gallery page: admins see the non-admin view until Firebase recovers, and nobody sees hidden data.
**Root Cause**: `FirebaseUser.get_current_user` keeps only the `User` row; the verified token's claims (`key_contents`) are dropped, so nothing in the request context carries the `admin` claim. Reading it from the token instead would be cheaper but weaker: a revoked claim would stay valid for the token's lifetime (up to an hour), where `auth.get_user` sees it at once. Audit round 4 skipped this for that reason.
**Fix**: _Errors fixed, cost still open._ `batch_load_is_admin_from_user` fails closed on `FirebaseError` (F043, tested by `test_a_firebase_error_on_the_admin_check_fails_closed` in `AnonymousPhotoUploaderTests` and `AnonymousSpottingsOnProfileTests`). The per-request cost is not fixed. Either cheaper-but-correct: call the check only when the page holds a hidden row (the profile has an anonymous event, a listed photo is on an anonymous event; the photo loader already does this). Reading the token's claim needs a decision on the revocation window first.
**Prevention**: A per-viewer gate should cost nothing for the viewers and pages it does not affect; an external call in a gate must fail closed.

### [2026-10-21] operation: the dev DB holds `Line.telegram_channel_id` uniqueness as a bare unique index, so name-based `DROP CONSTRAINT` fails

**Problem**: `manage.py migrate` of a plain `AlterField(unique=True -> False)` on `Line.telegram_channel_id` failed on the dev DB with `ProgrammingError: constraint "operation_line_telegram_channel_id_key" of relation "operation_line" does not exist`, while the test DB (built by migrations) applied it fine.
**Root Cause**: Schema drift. Migrations create a UNIQUE **constraint**, but the dev DB (restored from a dump) has only a unique **index** of the same name, and no `_like` index. Django's AlterField emits `ALTER TABLE ... DROP CONSTRAINT <name>`, which cannot drop a bare index. Seen only on this column (`code`/`display_name` are real constraints); production's form is unverified.
**Fix**: `operation/migrations/0018` drops the uniqueness by column through `connection.introspection.get_constraints()`: `DROP INDEX` for an index, `DROP CONSTRAINT` for a constraint, plus the `_like` index (`d0a2dd9`). Run forward, reverse and forward again on the dev DB.
**Prevention**: Before a migration that removes or renames a constraint or index, compare `pg_constraint` / `pg_indexes` on the dev DB with what migrations would build, and drop by column rather than by name when they differ.

### [2026-10-20] operation: date-only `lastSpottingDate` cannot order same-day sightings

**Problem**: "Most Recently Spotted" on the line overview showed vehicle 110 (MRT Kajang Line) although 151 was spotted later. Seven vehicles tied on `lastSpottingDate` 2026-10-18 and the frontend picked by list order (its comparator never returned `0` on ties).
**Root Cause**: `Event.spotting_date` is a `DateField`, so `Vehicle.last_spotting_date` has no time of day and cannot separate same-day sightings.
**Fix**: `eff71aa` added `Vehicle.lastSpottedAt: DateTime` (`scalars.py::last_spotted_at` → `last_spotted_at_from_vehicle_loader` → `batch_load_last_spotted_at_from_vehicle_id`). One `DISTINCT ON` query returns the `created` of each vehicle's event with the highest `(spotting_date, created)`, excluding the same statuses as `lastSpottingDate`. The frontend sorts by `lastSpottingDate`, then `lastSpottedAt`. Pinned by `tests/operation/test_last_spotted_at_loader.py`.
**Prevention**: Never order by a date-only column when rows can share a day; add a timestamp tiebreaker and test with several rows on one day.

### [2026-10-19] tests: async pytest tests under `tests/` commit rows outside the test transaction — a kept test DB then breaks `manage.py test --keepdb`

**Problem**: After a pytest run that includes the async tests under `tests/`, `manage.py test --keepdb` reports about **47 errors** against the kept test database.
**Root Cause**: The async pytest tests commit rows outside the per-test transaction, so the kept DB carries that data into the Django runner.
**Fix**: _Workaround._ After any pytest run, run `docker compose exec app python manage.py test` **without** `--keepdb` to rebuild the test DB (noted in `AGENTS.md`).
**Prevention**: Never run pytest and `--keepdb` against the same test DB back to back. If the Django run suddenly shows dozens of errors after a pytest run, suspect the kept DB before the code.

### [2026-10-19] incident: `DjangoOptimizerExtension` cannot see objects a DataLoader returns — pulse-link N+1 on the front-page `lines` query

**Problem**: The front-page `lines` query resolved each line's pulse links through a loader, and every link lazy-loaded its `user` and `lines`, one query per link.
**Root Cause**: `DjangoOptimizerExtension` optimizes only the queryset Strawberry-Django builds for the field it resolves. Rows a DataLoader returns come from a plain queryset it never inspects, so their relations are not prefetched.
**Fix**: `25eda73`: `incident/services/line_status.py::_links_by_id` uses `select_related("user").prefetch_related("lines")`. Pinned by `tests/incident/test_line_status_loader.py::test_pulse_links_query_count_does_not_scale_with_link_count`.
**Prevention**: A loader that returns model instances must apply its own `select_related` / `prefetch_related` for every field its GraphQL type resolves. Pin it with a `CaptureQueriesContext` count test.

### [2026-10-01] incident: `tree_queries` puts its loop protection in `clean()`, so a plain `save()` writes a **silent cycle no tree query can reach**

**Problem**: `django-tree-queries` rejects a cycle only in `TreeNode.clean()`, which only `full_clean()` runs, so `link.parent = other; link.save()` writes a cycle with no error. The recursive CTE anchors on `parent_id IS NULL`, so a node inside a cycle is unreachable from **every** tree query (`descendants()`, `ancestors()`, the loader's subtree fetch return nothing), and `ancestors()` *on* the cycled node raises `DoesNotExist` (a 500, not `[]`). There is no API repair path, only a hand-written `UPDATE`.
**Root Cause**: A cross-row invariant cannot be a row `CHECK`; the library put it in the framework hook Django treats as opt-in, so it is only as strong as caller discipline, and no default caller has it.
**Fix**: `SocialMediaLink.save()` runs `_guard_tree_cycle` **before** `super().save()` and raises `django.core.exceptions.ValidationError` (the type `TreeNode.clean()` raises; not `IncidentServiceError`, which a model cannot import without a cycle; not `assert`, stripped under `python -O`). A self-parent is caught up front because the ancestor walk cannot see it. `full_clean()` is not called: it would revalidate every field on every save. The check is skipped when `update_fields` omits `parent`, and **both** spellings count: Django accepts a field's `name` or `attname` (`Model._save_table` keeps a field on `f.name in update_fields or f.attname in update_fields`), so `save(update_fields=["parent_id"])` writes the `parent` column. Matching `"parent"` alone was a live hole, verified by intercepting `Model._do_update` (the UPDATE carried `['modified', 'parent']`, no error). `telegram_provider.handlers`'s `save(update_fields=["status"])` still skips the two-query walk. `bulk_create`/`bulk_update` bypass `save()`, so `services/social_link_threads.py::_assert_no_cycle` re-checks before any write. Pinned by `tests/incident/test_social_link_tree_model.py::TreeCycleGuardTests`.
**Prevention**: Enforce a cross-row invariant on a self-FK model in `save()`, not `clean()`; read whether a library's loop protection lives in `clean()`, a constraint, or nowhere. Scope a two-query guard to the field that can violate it, and when the scope is a string match on `update_fields`, match every accepted spelling (name and attname).

### [2026-10-01] incident: `tree_path` is a recursive-CTE **annotation**, not a column — five ORM idioms that are correct elsewhere break on it

**Problem**: `django-tree-queries` stores nothing: `tree_path` / `tree_depth` / `tree_ordering` are computed per query by a CTE the library prepends. Consequences:

- **A bare `SocialMediaLink.objects` has no tree fields.** `objects.get(pk=…).tree_path` raises `AttributeError`; add them with `with_tree_fields()` or read them off `ancestors()` / `descendants()`, which add them implicitly.
- **They are gone after `save()` / `refresh_from_db()`**; only the queryset result carried them.
- **`.update()` on a queryset filtered by a tree field breaks** with `no such column: __tree.tree_path` (UPDATE targets the base table, the filter references the CTE alias). Use `filter(pk__in=…)` or `bulk_update`.
- **The CTE identifier `__tree` is library-internal.** `schema/resolvers.py::_in_window_subtree_roots` depends on it via `RawSQL("(__tree.tree_path[1])::bigint")`; an upstream rename surfaces as a `ProgrammingError` on the first collapsed windowed feed, not as an empty list.
- **Only an explicit `.order_by(…)` suppresses the implicit ordering; a bare `.order_by()` does not.** The compiler adds `ORDER BY tree_ordering` under `if not (skip_tree_fields or self.query.order_by)` and `query.order_by` is a tuple, so a bare `.order_by()` leaves it empty (falsy) and the depth-first sort of the whole table on an un-indexable computed array is still added. `.distinct()` is conditional: `skip_tree_fields = (query.distinct and query.subquery) or <any summary annotation>`, so it suppresses tree columns and ordering only in a **subquery**, which is exactly where the window subquery needs it (and why it is also the dedup that subquery wants). An explicit `.order_by(…)` on a tree queryset replaces the depth-first order outright, so it is a semantic choice, not cosmetic.

**Root Cause**: The library is a queryset compiler that rewrites the statement and joins a CTE named `__tree`, not a model mixin that adds columns, so every ORM assumption about columns, aliases and ordering is false here.
**Fix**: _Use, do not fight._ The cycle guard calls `ancestors()` rather than reading `tree_path` off a bare manager; structural writes go through `bulk_update`; `.distinct()` does dedup and ordering suppression in one call. Raw SQL is unavoidable only in the window subquery: the library's `tree_path__contains` lookup is literal-only (`OuterRef("pk")` raises `TypeError`) and `RawSQL` cannot carry an `OuterRef` parameter.
**Prevention**: Confirm the queryset is a `TreeQuerySet` before touching `tree_path`/`tree_depth`; never hand a tree field to `.update()`, `.only()`/`.defer()` or a raw alias list; grep for `__tree` before bumping the library. For "no ordering" use `.distinct()` (in a subquery) and read the compiler before assuming `.order_by()` does it.

### [2026-10-01] incident: `position` is a stored sequence the library does **not** maintain — re-parenting never recomputes it

**Problem**: `OrderableTreeNode` gives `position` a column, default `0` and a `save()` auto-assign of `max(siblings) + 10`, and nothing more. The stored number stops being a sequence when:

- **A row is re-parented.** It keeps its old number, lands arbitrarily in the new sibling set and can tie with a sibling, making `ORDER BY position` non-deterministic.
- **Two inserts race.** The auto-assign is a non-atomic read-then-write; concurrent inserts can read the same `max()`.
- **`bulk_create` is used.** It bypasses `save()`, so no position is assigned (`0`).
- **A link is ungrouped.** `ungroup_social_media_links` clears `parent` only, so a promoted link keeps its number and can tie with a root. Every root is one sibling set with its own numbering, so the tie is legal, but `position` is never unique.

**Root Cause**: The library treats `position` as an append-only hint, enough for a tree nothing re-parents. Nothing recomputes ranks on a structural change, so the invariant is entirely the caller's.
**Fix**: `services/social_link_threads.py::_reindex_siblings` renumbers the **whole** affected sibling set to `10, 20, 30, …` on every structural write: arriving rows first, then stayers in `(position, pk)`, with `dropped` naming rows that left so the vacated slot closes. Migration `0031` ranks with the same `× 10` stride.
**Prevention**: Treat a stored ordering column as the service's job: on any re-parent, reorder, promote or demote, compute the whole affected set's ranks and write them explicitly. Never rely on the auto-assign or let `bulk_create` produce rows in an ordered set.

### [2026-10-01] incident: adding a `Meta.ordering` default to an existing model changes every queryset that relied on nothing — and `position` is not grouped by parent

**Problem**: `0031` gave `SocialMediaLink` `Meta.ordering = ["position"]` (inherited from `OrderableTreeNode.Meta`). On a tree model that is not inert: the library's compiler reads `sibling_order = opts.ordering or opts.pk.attname` to build the computed `tree_ordering` column behind every tree query.

- **Tree queries change behaviour.** Sibling rank inside the depth-first `tree_ordering` went from `id` to `position`, so tree queries return a different sibling sequence, and a `position` collision makes it non-deterministic (two siblings at one depth yield the same `tree_ordering` string).
- **`position` is a sibling order and nothing groups by parent.** Every level numbers its children from the same base, so a child can carry its parent's `position`. Sorting a flat mixed-level queryset by it neither expresses siblinghood nor clusters by depth. Bucket on `parent_id` first, as `loaders.py::_sibling_groups` does in Python.
- **An explicit `.order_by()` replaces the depth-first order** (see the `tree_path` entry above).

**Root Cause**: `Meta.ordering` reads as a declaration about data ("a link has a position") but Django applies it to every unordered query, and this library also consumes it as a ranking input, so a change reaches further than expected. The second trap follows from a column scoped to the parent, not the table.
**Fix**: _Audited, not fixed by construction._ Every `SocialMediaLink` queryset was reviewed; those whose order is not the sibling order now say so: `line_status.py::_links_by_id` and `seed_demo_data` call `.order_by()` to clear the default, as does `loaders.py::batch_load_sublink_subtrees` (sorts per sibling set in Python; the order "cannot be expressed in SQL for a multi-level fetch"). The feed was unaffected because every surface already orders explicitly (`-occurred_at, -id`).
**Prevention**: When adding or changing a `Meta.ordering` default, grep every queryset on the model and decide each deliberately; the audit is the deliverable ("nothing obviously broke" is not evidence). Ask what else reads `Meta.ordering` (here a query compiler). Say on the field and every GraphQL field exposing it that a parent-scoped column is never a global sort key.

### [2026-10-01] incident: `tree_filter` / `tree_exclude` on the window subquery is not a performance tweak — it silently changes the answer

**Problem**: The library's documented lever restricts the base table *before* the recursion. That is harmless for "descendants of this node" and wrong for anything about a *whole* tree. Applied to the rank table in `schema/resolvers.py::_in_window_subtree_roots` (maps each in-window link to its conversation root via `tree_path[1]`), filtering to in-window rows deletes an out-of-window **root** from the CTE, the recursion cannot reach anything below it, and each orphaned descendant becomes the root of its own truncated tree. `tree_path[1]` then returns the descendant, and the `collapseThreads` window silently stops widening to the subtree: no error, no empty list, just conversations vanishing from a day-grouped feed. Any tree filter also forces the `__rank_table` variant (a `ROW_NUMBER()` window over the whole table) instead of the cheap `__tree`-only template.
**Root Cause**: A base-table filter changes the *tree*, not just the row set. The anchor is `parent_id IS NULL`, so removing a node removes everything it was the only path to.
**Fix**: _Avoided by construction._ `_in_window_subtree_roots` returns the unfiltered `__tree` subquery (reasons in its docstring): the widening must reach out-of-window nodes (`_event_window` still ORs in the plain `occurred_at >= bound`, so the subquery is additive), and moderation is root-only and would be smuggled back in through the widening.
**Prevention**: Before applying `tree_filter`/`tree_exclude`, state whether the answer depends on nodes the filter removes; if so, leave the subquery unfiltered and put the predicate on the outer query. The window subquery is unfiltered by design (no status, moderation or `incident_id` filter) and that is load-bearing. Verified on a 3-level tree whose root and child are both out of window: the unfiltered subquery admits the root, the filtered one does not.

### [2026-10-01] incident: the library's tree FK is hardcoded `on_delete=CASCADE` — overriding it to `SET_NULL` works only because the tree is found by field **name**

**Problem**: `tree_queries` declares the parent FK on its abstract base with `on_delete=models.CASCADE`; `SocialMediaLink` needs deletion to **promote** sublinks to roots instead. The override is safe but not obviously so: the library locates the tree by the field **name** `parent` and its CTE hardcodes the column (`"parent": "parent_id",  # XXX Hardcoded.`), never inspecting `on_delete`. Changing only `on_delete` is safe; **renaming the field breaks the tree** with a `ProgrammingError` or a quietly empty tree, because nothing checks the name at import.
**Root Cause**: `on_delete` is a per-model policy declared once on the base, and the tree's correctness rests on a naming convention the library does not state as a requirement.
**Fix**: `SocialMediaLink.parent` is declared on the concrete model as `TreeNodeForeignKey("self", null=True, blank=True, default=None, on_delete=SET_NULL, related_name="children")` (`incident/models.py`); the hardcoding is untouched, so the coupling is recorded, not removed. Pinned by `tests/incident/test_social_link_tree_model.py::TreeDeletePromotionTests` (the subtree survives deletion **and** stays reachable from its new root).
**Prevention**: Overriding a third-party abstract FK's `on_delete` is fine; grep the library for the field name before renaming it, and pin any non-default `on_delete` with a test.

### [2026-10-01] tests: fixtures built as offsets from "now" or a rollover helper flip at calendar / service-day boundaries

**Problem**: Two tests passed all day except at one boundary.

- `common/tests.py::CommonGraphQLTests.test_get_user_data_query_profile_aggregates` made two of six events `today - 1 day` and asserted the current month's `MONTH` `spottingTrends` bucket held six. On the 1st, yesterday is last month, so it failed with `4 != 6` (`Ran 494 tests … FAILED (failures=1)`, the suite's only failure on 2026-10-01). The neighbouring `aupdate(created=yesterday_dt)` was irrelevant: grouping is on `spotting_date`.
- Two fixtures in `tests/incident/test_social_link_feed_ordering.py` used `boundary = service_day_start(timezone.now())` and `root = boundary + timedelta(hours=2)`. `service_day_start` is the service day at `DAY_START_HOUR = 3` and **before 03:00 resolves to the PREVIOUS day's 03:00** (`if now < candidate: candidate -= timedelta(days=1)`), so between 00:00 and 03:00 "today 05:00" was yesterday 05:00, a root believed inside the window sat on its lower bound, and `assertEqual(self._ids(self._feed(lastWeekOnly=True, collapseThreads=True)), [])` returned `[root.id]` (pre-fix at 00:05: `AssertionError: Lists differ: ['16784'] != []`). The sibling fixture `test_both_window_flags_together_carry_one_recursive_cte_each` had the same latent failure behind a reassuring comment.

**Root Cause**: A relative fixture instant asserted against an absolute calendar bucket, or an offset from a helper with a discontinuity: `service_day_start` is hour-derived and moves back at 03:00, whereas `last_week_start` is date-derived and stable, so `last_week_start + N days` is safe. `USE_TZ = False` hides it: boundary, fixture and resolver read the same naive local clock, so nothing raises.
**Fix**: `73142d4` made the month test's second day month-relative (yesterday, or today on the 1st) and the `withMostEntries(DAY)` expectation follows it. `ba4447d` re-anchored the feed fixtures to absolute wall time: `today_midnight = datetime.combine(timezone.now().date(), time.min)` plus fixed offsets (`root = today_midnight + timedelta(hours=2)`, `child = today_midnight - timedelta(days=10)`, `grandchild = today_midnight - timedelta(days=11)`; CTE-count test: `root = today_midnight - timedelta(days=7)`, `child = today_midnight + timedelta(hours=3)`, outside both windows' bounds at every hour). Assertions kept; comments now true at any hour.
**Prevention**: Anchor fixture dates to the bucket they feed (calendar midnight plus a fixed offset), not "now ± n days" or a rollover helper (those are the resolver's bounds; use them only in a test about the boundary). A fixture that must sit inside a window must hold at both ends of the discontinuity, and its comment should say which instant it is. Audit a suspect fixture by re-running the module with `django.utils.timezone.now` frozen at several hours (00:05, 02:59, 03:00, 03:05, 23:55), which is valid only for fixtures that set `created` explicitly (see the `created` entry below).

### [2026-09-30] incident: `SocialMediaLinkInput` is replace-not-patch — `occurredAt: null` is destructive

**Problem**: `update_social_media_link` treats the input as a **full replacement**: `link.url = write.url`, `link.title = write.title or ""`, and four unconditional `.set()` calls (`categories`, `lines`, `vehicles`, `stations`). Only `description`, `status`, `incident_id` and `occurred_at` are conditional, so a partial payload blanks the title and strips all four tag sets. `occurred_at` is `NOT NULL` with a deliberately asymmetric tri-state: omitted = unchanged, value = set, explicit `null` = **reset to `link.created`**. The usual `?? null` serialisation of an optional field is therefore a destructive write that moves the row to another calendar day in every `occurred_at` ordering.
**Root Cause**: An input that doubles as a patch payload invites partial construction sites; "absent" had no safe meaning before the tri-state, and `null` (formerly "clear this optional field") had to be redefined for a `NOT NULL` column.
**Fix**: _Documented, not structurally enforced._ The contract is in the comment on `SocialMediaLinkInput.occurred_at` (`incident/schema/inputs.py`) and the service's branch comments, pinned by `tests/incident/test_social_link_occurred_at_write.py` (`UpdateOccurredAtTests`, `OccurredAtMutationTriStateTests`). The GraphQL layer maps `Maybe` to the service sentinel by hand (`OCCURRED_AT_UNSET if not input.occurred_at else input.occurred_at.value`) because `Some.__bool__` is always `True`. Every construction site was audited in the same change.
**Prevention**: Adding a field to a replace-not-patch input changes **every** caller: grep every construction site and confirm each re-sends the field or may reset it. Treat `null` as a value with meaning; never let a `?? null` default stand for "unchanged". The structural fix (a separate patch input) is not done; treat replace semantics as a known sharp edge.

### [2026-09-26] incident: every stored datetime is naive **local** time (`USE_TZ = False`) — axis of two traps

**Problem**: With `USE_TZ = False` and `TIME_ZONE = "Asia/Kuala_Lumpur"` every stored datetime is naive local wall time. Two surfaces made that internal convention an external hazard (second surface found 2026-09-30):

- **Export**: `manage.py export_official_posts` writes `posted_at` as the stored column's own `isoformat()`, so a post the X API reported as `2026-09-26T03:15:00Z` exports as `2026-09-26T11:15:00`, a true instant with no offset, in a file meant to leave this system. The `--since`/`--until` window is unaffected (aware bounds convert into the same storage frame).
- **Migrations**: `0030`'s `occurred_at = COALESCE(posted_at, created)` must be a straight byte copy. The obvious Python loop (`link.occurred_at = link.posted_at or link.created` + `bulk_update`) round-trips every value through the field adapter and shifts the table by +08:00, invisible at minute precision and later visible as links ordered into the wrong calendar day against `currentServiceDayOnly` / `lastWeekOnly`.

**Root Cause**: `USE_TZ = False` makes the storage frame an application convention, not a DB guarantee: nothing raises or warns, and the naive value looks right everywhere it is read. A per-row Python loop is the usual shape of a Django data migration and the one shape that silently re-interprets stored bytes.
**Fix**: _By design, documented._ The exported value is the stored column verbatim (spec §6.1); consumers re-anchor with `settings.TIME_ZONE`. `0030` uses `update(occurred_at=Coalesce("posted_at", "created"))` (reverse: `update(occurred_at=F("created"))`) and its docstring bans `make_aware`/`make_naive`/`astimezone`/`localtime`. Values are pinned by literal in `tests/incident/test_social_link_occurred_at_backfill.py` and `test_official_post_occurred_at.py`.
**Prevention**: When a value crosses the app boundary (export, GraphQL, webhook), decide between "the stored value" and "the same instant in UTC" and pin it with a docstring and a test. A migration copying a datetime between columns is one SQL expression (`Coalesce`, `F`), never a loop. Do not "repair" a `posted_at`/`occurred_at` divergence by converting one into the other: both come from the same `RawPost.posted_at` on the automated path, so `make_aware`/`astimezone` would double-shift every post; the only legitimate divergence is the `Some(None) → link.created` reset. If `USE_TZ` ever flips to `True`, re-check the export: strings gain an offset and published datasets shift.

### [2026-09-30] incident: the keyset cursor is field-agnostic — a stale token still decodes

**Problem**: `incident/schema/keyset.py` encodes a timestamp and a row id and **no column name**:

- **(a) A cursor minted before a column change still decodes.** A pre-`0030` token (a `created` timestamp) is accepted by the post-`0030` resolver and silently means "resume after this `occurred_at`": skipped or repeated rows, no error. The same applies to `CalendarIncidentScalar.links`, and the frontend can hand a nested page-1 cursor to the root query, so one stale token crosses surfaces.
- **(b) The helper serves two columns.** `SocialMediaLink` orders on `occurred_at` (root `publicSocialMediaLinks` and nested `CalendarIncidentScalar.links`); `get_line_status_reports` orders on `LineStatusReport.created` (deliberately: a report *is* its creation instant). Names and parameters are not field-specific, so a copied resolver can silently paginate the wrong column. Re-checked 2026-10-01: the link-tree wave changed `Meta.ordering`, page composition (`collapseThreads` narrows to roots *before* the cursor) and added a sort-free nested `sublinks` but left both sort columns alone, so it is not a new instance. `sublinks` has no `first`/`after` and mints no cursor (depth bounded by write-side `MAX_THREAD_DEPTH`); a paginated sublink field would be a *third* consumer and a third review of this entry.

**Root Cause**: One wire format shared across surfaces is the right design (it lets the frontend hand a nested cursor to the root query), but "which column is this?" is a caller property enforced only by convention, and changing a sort column changes the meaning of an opaque token, which cannot signal that.
**Fix**: _Not fixed — accepted, documented._ `get_public_social_media_links`'s docstring says in-flight cursors across the deploy are not guaranteed seamless and the feed should restart from page one; `keyset.py`'s module docstring names both consumers and states hazard (a) ("an opaque payload for one column is happily accepted by a consumer on another").
**Prevention**: (a) Changing a cursor's sort column requires a **versioned encoding** (`"o1:"`/`"c1:"`, rejected loudly on mismatch) or **forcing clients back to page one**; when reviewing an `.order_by()` change on a paginated resolver, inspect every producer of its cursors. (b) When copying the helpers into a new resolver, rename local variables to the column actually ordered on and add the resolver to the `keyset.py` docstring, which makes the consumer count checkable from one file. A third column needing its own cursor is the moment to version the encoding.

### [2026-09-30] tests: `created` is stamped from the real clock — neither `create(created=…)` nor patching `timezone.now` moves it

**Problem**: Tests needing a `SocialMediaLink` / `LineStatusReport` (any `TimeStampedModel`) at a given `created` cannot use `create(..., created=<datetime>)`: `auto_now_add` ignores it, every row gets "now", day-grouping assertions collapse into one day and the test passes for the wrong reason. Recurred 2026-10-03: with `django.utils.timezone.now` patched to `2026-10-03 00:05`, `LineStatusReport.objects.create(...)` stored `created = 2026-10-03 00:15:48` (the real clock) while `service_day_start(...)` resolved against the frozen time, so `assertEqual(len(buckets), 24)` failed with `0`, indistinguishable from the 03:00-rollover trap being audited. Patching to an instant later than the real clock is no workaround: a row stamped before 03:00 real time then falls outside the frozen day.
**Root Cause**: `model_utils/fields.py` does `from django.utils.timezone import now`, so `AutoCreatedField.pre_save` (every `TimeStampedModel.created`) calls a captured function object that patching the `django.utils.timezone.now` attribute cannot reach; a plain `models.DateTimeField(auto_now_add=True)` calls `timezone.now()` and *is* patched (verified with `inspect.getsource`). Only `QuerySet.update()` writes the column directly.
**Fix**: Create, then stamp: `Model.objects.filter(pk=link.pk).update(created=<naive datetime>)` and `link.refresh_from_db()` (`PublicFeedContractTests._link`, `PublicFeedLastWeekAndDayAlignTests._link`); with `USE_TZ=False` the value is naive Asia/Kuala_Lumpur and maps onto the day the resolver groups by. Service-day history fixtures set `created` explicitly this way; resolver-level tests that must use the loader's real `now` stamp rows on the **current hour**. No production change.
**Prevention**: Never expect `create(created=…)` to stick on a `TimeStampedModel`; insert then `.update()`. A frozen-clock run only proves anything for fixtures that set `created` explicitly or anchor to real now; when one fails, check the sign first (`created` later than the frozen `now`, or before the frozen day's 03:00, means the stamp, not the code). Assert day-grouping against distinct stamped days, not wall-clock now.

### [2026-09-12] rosak: the test-runner ground truth (ways the gate lies)

**Problem**: The documented test gate does not do what it says (items added through 2026-10-01):

- **`--parallel` is broken.** It crashes with `TypeError: cannot pickle 'traceback' object` as soon as any outcome carries a traceback, so a failing test surfaces as that pickling error instead of its own failure. The serial runner is the only reliable gate. CI (`.github/workflows/test.yml` Step 5) still runs `manage.py test --parallel --keepdb`: green while everything passes, a misleading `TypeError` on the first failure, and it never runs `tests/`.
- **`--keepdb` loses migration-seeded rows.** `TransactionTestCase` truncates tables, including rows from data migrations, and `--keepdb` never re-runs them: tests fail with `Clearance.DoesNotExist` and seed assertions. `get_or_create` what a test needs, or recreate the database.
- **Concurrent runs collide.** Two `manage.py test` runs share the single `test_postgres` database and truncate/recreate each other's tables. The wreckage looks like real failures: a storm of `common_vote.content_type_id` FK violations and dozens of `DuplicateDatabase` setup errors. Run one process at a time; suspect a collision before a code bug.
- **The top-level `tests/` tree is invisible to the bare run.** It has no `__init__.py`, so `manage.py test tests.operation` dies in discovery (`TypeError: expected str, bytes or os.PathLike object, not NoneType`) and plain discovery skips its pytest-style tests. pytest, `pytest-asyncio` and `pytest-django` are installed in the `app` container (`docker compose exec app python -m pytest tests/operation --collect-only -q` collects 11) but are **not declared** in `pyproject.toml`, `requirements.lock` or `requirements-dev.lock` (a rebuild from the lockfiles would lose them), and `pytest-cov` is absent; the host's system pytest lacks the plugins (`python3 -m pytest tests/incident --collect-only` → 7 collected, 40 collection errors). Full dotted module labels *do* resolve under the Django runner (`manage.py test tests.incident.test_social_link_threads --keepdb`).
- **Each wave of `tests/` modules widens the blind spot.** 2026-09-30: six modules under `tests/incident/` (119 test functions by AST) were invisible to the bare run. 2026-10-01: three more (`test_social_link_tree_model` 27, `test_social_link_tree_migration` 13, `test_social_link_position_field` 16), and 192 tests green across the seven incident modules by full dotted label, none of them in the bare 494-test run. A red bare gate is evidence about the app modules; silence is evidence about nothing in `tests/`.

**Root Cause**: `tests/` is a namespace package, so Django's label discovery cannot resolve it and plain discovery skips it; nothing enforces that a suite joins a gate.
**Fix**: _Workaround._ Runnable tests live in app modules (`operation/tests.py`, `incident/tests.py`, `rosak/tests/…`) and run by app label (`manage.py test operation incident rosak`). `tests/` tests run by full dotted label under the Django runner, or under the container's pytest (then rebuild the test DB, see the 2026-10-19 entry); declaring pytest in the lockfiles or adding an `__init__.py` would make them part of the gate.
**Prevention**: **A new backend test nobody's gate runs is not a test.** Put it where `manage.py test` collects it (app `tests.py` / `rosak/tests/`), or run it by its **full dotted module label** in the same change and say so in the progress entry. Never report "N tests added" without the command that executes them. Use the serial runner locally and when triaging a CI failure, because `--parallel` hides the real error behind the pickling `TypeError`.

### [2026-09-28] incident: the official-post poll's opt-in is read twice with different lifetimes — only `celerybeat` dispatch sees it

**Problem**: `OFFICIAL_POST_POLLING_ENABLED` (default off) is read in two places. `rosak/celery.py` builds `beat_schedule` **at import**, so toggling the env var and restarting only `celeryworker` changes nothing: the 5-minute `ingest_official_posts` tick keeps running (or never starts) until `celerybeat` restarts. `incident/tasks.py` re-reads the setting every run, so a manually enqueued run and a beat-dispatched run can disagree with the value just toggled.
**Root Cause**: The schedule is a module-level dict evaluated once at import; the task guard is a per-run read. The two layers (dispatch gate + execution gate) are deliberately independent, which makes "did my env change apply?" ambiguous if only one service restarts.
**Fix**: _By design, documented._ The settings comment and the `docs/APPS.md` beat table state that toggling needs a `celerybeat` restart. Verify with `docker compose exec app python -c "from rosak.celery import beat_schedule; print('ingest_official_posts' in beat_schedule)"` after the restart.
**Prevention**: Every new env-gated beat entry states the restart requirement in its settings comment and the APPS.md beat table; never verify a schedule toggle by looking at the worker alone.

### [2026-09-28] tests: the debug toolbar breaks every `self.client` request, and the cache is Redis

**Problem**: All 30 `XWebhook*` tests errored with `NoReverseMatch: 'djdt' is not a registered namespace`, and handle-resolution tests failed like a logic bug (a cache hit from a previous run changed the answer). Two environment traps that contradict the docs.
**Root Cause**: (1) `DEBUG_TOOLBAR_CONFIG["SHOW_TOOLBAR_CALLBACK"]` closes over the **module global** `DEBUG` (true in dev) while the test runner sets `settings.DEBUG = False`: `rosak/urls.py` withholds the `djdt` routes, but the middleware (inserted at import while `DEBUG` was true) still renders and `_postprocess` reverses `djdt:render_panel` unconditionally. (2) `CACHES["default"]` is `RedisCache`, **not** `DummyCache` (the swap only applies when `DEBUG` is true, and this environment is the opposite); user-id caches used `timeout=None`, so keys survived across runs and test classes.
**Fix**: Client-based test classes carry `@modify_settings(MIDDLEWARE={"remove": ["strawberry_django.middlewares.debug_toolbar.DebugToolbarMiddleware"]})` (inline in `operation/tests.py` and `rosak/tests/test_version.py`; alias `no_debug_toolbar` in `incident/tests.py`). The cache-hit instance went away when handle resolution moved to the account registry (`services/x_webhooks.py::_resolve_account`; `_resolve_user_id` no longer exists), but the lesson stands for any cached lookup.
**Prevention**: Any new test class using `self.client` needs the toolbar removed. Any test whose assertions depend on a cache *hit* must pin `CACHES` to a private `LocMemCache` with its own `LOCATION` and not reuse a cached key across tests. Do not trust the `DummyCache` note for this environment; check `settings.CACHES` first.

### [2026-09-26] incident/telegram_provider: an outbound audit row with no `payload["message"]` is silently un-approvable

**Problem**: `handlers.approve` resolves a replied-to message by JSONB lookup on `telegram_log__payload__message__message_id` + `__chat__id`. That block is written by `views.TelegramInbound` for **inbound** rows, so an admin replying `/approve` to an official-post notification got the generic "No media awaiting review found for this message." — indistinguishable from replying to an ordinary chat message, with no hint the notification was real.
**Root Cause**: `TelegramLogs.payload` is a free-form `JSONField` with no constraint, and `send_message` created its OUTBOUND row *before* the send, so it had no `message` block. Nothing asserted that an outbound row is reply-resolvable.
**Fix**: `send_message` gained keyword-only `return_log=False`; when set it stamps `payload["message"]` (`message_id` + `chat.id`, mirroring the inbound shape) before `asave()` and returns `(message, log)`, which `incident.tasks._notify_new_link` joins to the `SocialMediaLink` via `TelegramSocialMediaLinkLog`. The default path deliberately does **not** stamp, so existing callers are unchanged. Tests: `SendMessageTests`, `ApproveHandlerTests`.
**Prevention**: Any new "reply to this message to act on it" feature must call `send_message(..., return_log=True)` and persist the returned log. If a reply handler reports "not found" for a message the bot demonstrably sent, check `TelegramLogs.payload->'message'` on that row before suspecting the handler.

### [2026-09-22] tests: entering async code and scoping assertions

**Problem**: Three ways a test asserted nothing or against the wrong row (last found 2026-09-26):

- **`asyncio.run` sees no test data.** `asyncio.run(handlers.approve(update))` inside a `TestCase` "found nothing" the test had just created: the async ORM ran on a different connection than the test transaction. `async_to_sync` passed with no other change (it runs on the calling thread, so the wrapping transaction applies). A sync `Model.objects.create` inside async code raises `SynchronousOnlyOperation`; use `acreate`/`asave`.
- **Patching an async symbol.** A `MagicMock` over an async function fails because `async_to_sync` awaits the *call result*: use a real `async def`/`AsyncMock`, and patch the symbol **where it is imported** (`incident.tasks.send_message`, not `telegram_provider.utils.send_message`). A module-level `from … import name` also defeats `mock.patch.object` on the source module.
- **`Vote` assertions were unscoped.** `Vote.objects.filter(object_id=…)` can match another content type's row (object ids are unique only per content type), making `tests/incident/test_chronology_mutations.py::test_chronology_upvote_changes_downvote` order-dependent. Not fixed: scope by `content_type` (ideally `user`); never treat `object_id` alone as identifying a vote.

**Root Cause**: Connection/transaction identity is invisible in test code, and identity is compound (`user`, `content_type`, `object_id`) where the assertion used one part.
**Fix**: Patch the admin check where it is looked up: `rosak.permissions.has_admin_claim` for function-local imports, the consumer module for module-level ones; never let a `MagicMock` user reach it unmocked (`51f2f69`). Use `async_to_sync`, never `asyncio.run`, to enter real async code from a `TestCase`.
**Prevention**: If a query inside async code "finds nothing" the test just created, suspect the connection, not the filter: assert a known-id lookup before rewriting the query. Always filter `Vote` assertions by `content_type`.

### [2026-09-24] telegram_provider: `error_handler` only prints and `/dadjoke` blocks the event loop (retry loop now bounded)

**Problem**: `/dadjoke` (`handlers.dad_joke`) does a blocking `requests.get` inside an async handler, blocking the event loop. `utils.infinite_retry_on_error` (a `while True` loop with 10s sleeps) could pin a worker forever, and `error_handler` only `print`ed because the admin alert path was commented out.
**Root Cause**: Ad-hoc resilience, a commented-out admin alert path and unbounded retries.
**Fix**: `0d1c3a4` (governed egress path): `infinite_retry_on_error` was replaced by the bounded `telegram_provider.utils.retry_on_error` (`max_retries=3`, exponential backoff), and `error_handler` now also sends the report to `TELEGRAM_ADMIN_CHAT_ID` through `send_message` when it is set (it still `print`s). Still open: `/dadjoke` blocks.
**Prevention**: Route all outbound messaging through the governed `send_message` path (logs `OUTBOUND`, splits at 4096 chars, dead-letters); make third-party fetches async or `sync_to_async`; every retry loop needs a bound.

### [2026-09-24] compose: recreate the credential-mounting services one at a time

**Problem**: `docker compose up -d` recreating `app` + `celeryworker` + `celerybeat` together intermittently fails with `OCI runtime create failed: ... not a directory: Are you trying to mount a directory onto a file (or vice-versa)?`; the affected containers exit 127/1 and the stack comes up half-dead.
**Root Cause**: Docker Desktop's WSL2 bind-mount backend races when the same host file (`~/.firebase/rosak-...json`) is bind-mounted into several containers created in parallel.
**Fix**: Recreate sequentially: `docker compose up -d --no-deps app`, then `--no-deps celeryworker`, then `--no-deps celerybeat`, then `docker compose restart web` (nginx caches the resolved upstream IP and exits if `app` is unresolvable at startup).
**Prevention**: Avoid single-command recreation of the app family on this setup.

### [2026-09-22] rosak: nginx keeps a stale `app` upstream after a container restart — 502 from :8000

**Problem**: After `docker compose restart app` the container gets a new IP but nginx (started earlier) keeps the old one, so `http://localhost:8000/` returns 502 while granian inside `app` is healthy.
**Root Cause**: nginx resolves the upstream hostname once at startup and caches the IP.
**Fix**: `docker compose restart web`.
**Prevention**: Restart `web` alongside `app` whenever `app`'s IP changes; don't debug the app when the failure is only visible through :8000.

### [2026-09-12] rosak: container-created migrations are root-owned and unwritable by the host user — WORKAROUND

**Problem**: `makemigrations` inside the container creates root-owned files. `./dev_permissioner.sh`'s `chown` fails for a non-root host user (it needs sudo), and pre-commit's `end-of-file-fixer`/`ruff-format` then fail with `PermissionError`.
**Root Cause**: The container runs as root while the host user owns the checkout; there is no in-band ownership handoff.
**Fix**: _Workaround._ From the repo root: `docker compose exec app chown -R $(id -u):$(id -g) .`.
**Prevention**: Re-own container-generated files right after `makemigrations`, before any hook or `ruff format`.

### [2026-09-15] common: S3 uploads fail on OCI Object Storage — "AWS chunked encoding not supported"

**Problem**: Every `TemporaryMedia` save (incl. Telegram image attaches via `POST /upload/`) raised `botocore.exceptions.ClientError ... PutObject: AWS chunked encoding not supported.` Uploads reached OCI but were rejected with 501.
**Root Cause**: botocore >= 1.35 defaults `request_checksum_calculation` to `when_supported`, adding a CRC32 trailer (`Transfer-Encoding: chunked` + `Content-Encoding: aws-chunked` + `X-Amz-Trailer`) that OCI's S3-compat endpoint rejects. `AWS_S3_SIGNATURE_VERSION="s3v4"` does NOT help (already the default); this is a checksum-trailer issue, not a signature issue.
**Fix**: `os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")` in `rosak/settings.py`, so `PutObject` goes out as a plain body (verified botocore honors it on the django-storages client).
**Prevention**: Any botocore/boto3 bump must re-check this; if uploads regress with this error, re-apply `when_required`. `AWS_S3_CLIENT_CONFIG={"request_checksum_calculation": ...}` as a plain dict crashes botocore in django-storages 1.14.6; only the env var or a `botocore.config.Config` instance works.

### [2026-08-24] common: `ImgurStorage` — write path hot on every upload + silent credential failure

**Problem**: Two coupled defects left over from the Imgur → Discord migration:

- **Hot path**: `common/tasks.py` (`convert_temporary_media_to_media_task`) creates `Media` with `file=ContentFile(temp_media.file.url, …)`, routing every upload through `ImgurStorage._save` and a live Imgur API call, although `Media.file` is marked `# TODO: Deprecate` and Discord CDN is the real host.
- **Silent degrade**: `ImgurStorage.__init__` and the module-level `ImgurClient` swallow all exceptions and print `functionality disabled`; the `IMGUR_*` settings default to `""` (`rosak/settings.py`), so a deployment without credentials dies with `AttributeError` inside a broad `except Exception` and only increments `fail_count`: no upload can succeed although Discord is the host.

**Root Cause**: The migration left `Media.file` wired as the write path and never removed its five call sites (`STORAGE = ImgurStorage()`, `MediaMixin.__str__`, `add_width_height_to_media_task` filter, `medias_group_by_period ~Q(file="")`, `MediaAdmin.fields`). Fail-open init plus a broad exception hides the root error.
**Fix**: _Not fixed._ Needs a re-host backfill for pre-`0013` rows (fetch `i.imgur.com/<file>` → Discord webhook → fill `file_id`/`file_name`), then drop `Media.file` and delete `imgur_field.py`, `imgur_storage.py`, `management/commands/get_imgur_token.py`. Meanwhile make init fail loudly if `Media.file` is still required.
**Prevention**: Feature-flag the storage backend; block new `Media.file` writes behind the flag and alert on `ImgurStorage._save` after a cutoff. Validate required credentials at `check` time; never swallow storage init errors; replace the broad `except Exception` with typed handling plus an explicit dead-letter.

### [2026-08-24] common: a missing or disabled `FeatureFlag` silently disables uploads — and gates the GC

**Problem**: `should_upload_media()` (`common/utils.py`) is `feat_flag is not None and feat_flag.enabled`, so a missing row or the default `enabled=False` means off. `cleanup_temporary_media_task` early-returns on that same flag, so disabling uploads also halts the 30-day `TO_DELETE` GC and the staging bucket grows unbounded.
**Root Cause**: Ambiguous "missing = off" plus coupling the upload gate to garbage collection.
**Fix**: _Partly fixed._ Migration `0016_featureflag_alter_media_file_data` seeds one disabled row per `FeatureFlagType`; a row missing later (e.g. truncated by a `TransactionTestCase`) still reads as off. Still open: split the GC flag from the upload flag.
**Prevention**: Separate `IMAGE_UPLOAD` vs `STORAGE_GC_ENABLED` flags; tests needing the flag `get_or_create` it.

### [2026-08-24] common: `Media` scalar non-null mismatch (recurred in `operation` 2026-12-05)

**Problem**: `MediaScalar`/`MediaType` (`common/schema/scalars.py`) declare `width: int` / `height: int` non-null while `Media.width`/`height` are `null=True, default=None`, so exposing more rows raises non-null resolution errors on legacy media.

- **Recurrence 2026-10-21, `MediaType.file` (resolved).** It is non-null, but `Media.file` is `''` on 417 of the 2,856 rows of the dev DB, so `MediaType.get_queryset` now hides fileless rows from `medias` and `media(id)` (see Fixed). The widths below are still open.
- **Recurrence 2026-12-05, `operation` `Asset.officialid` (resolved).** The scalar declared `officialid: str` over a `null=True` column, so one lift or escalator with no official ID failed every query that selected it, including the station page and the line page's station assets (`Cannot return null for non-nullable field Asset.officialid.`). Every test fixture gave each unit an ID, so nothing noticed. It is `Optional[str]` now, an accepted breaking change in `rosak/tests/test_schema_snapshot.py`. Test: `operation/test_asset_officialid.py`. (`fd4d2ae`)

**Root Cause**: Scalar nullability was not matched to the model.
**Fix**: _Not fixed._ Make the scalar widths `Optional[int]` or backfill dimensions. For `file`: `Optional[DjangoFileType]` plus a `url` field on `MediaType`. The nullability change is a breaking change by graphql-core's rules, so it needs an entry in `EXPECTED_ACCEPTED_BREAKING_CHANGES` (`rosak/tests/test_schema_snapshot.py`, count pinned) and a regenerated snapshot.
**Prevention**: Contract test asserting model nullability matches Strawberry scalar nullability. Until one exists, give one test fixture a NULL in each nullable column a client query selects.

### [2026-08-24] admin: ModelAdmin configuration defects

**Problem**: Three admin defects remain, one theme: the admin is never smoke-tested.

- `operation.LineAdmin` assigns `list_editable` twice; the second wins and drops `status` inline editing.
- `TemporaryMediaStatus.RETRY_ELAPSED` (`common/enums.py`) is assigned nowhere, so permanently dead uploads stay in their cleared status with `fail_count` 5. Assign it at `fail_count >= 5` and persist the exception string into `metadata` (`common/tasks.py`).
- `chartography.SourceCustomLine.mapped_lines` uses an explicit `through`, so Django omits it from the admin form; `SourceCustomLineLineMapping` is unregistered and `SourceCustomLineAdmin` has no inline, so the admin-editable reconciliation escape hatch is unreachable.

**Root Cause**: Missing mixin, FK used as a text lookup, duplicate attribute assignment, a dead status enum never wired into the retry cutoff, an explicit through not paired with an inline.
**Fix**: _Partly fixed 2026-12-05 (`adf32cc`):_ `TemporaryMediaAdmin` inherits `JsonPrettifyAdminMixin` and returns the HTML, and both media admins search `uploader__nickname` and `uploader__firebase_id` (admin client tests in `common/test_upload_screening.py`). Open: fix `list_editable`; wire `RETRY_ELAPSED`; add a `TabularInline` for the through model.
**Prevention**: Admin smoke test hitting every `ModelAdmin` change view (and creating a `SourceCustomLine` mapping through the UI); exhaustive status-transition test asserting every enum member is reachable; review `list_editable`/`search_fields` when an admin changes.

### [2026-08-24] resolvers & loaders: per-key batch state and per-node re-fetch

**Problem**: DataLoader/resolver shortcuts that silently return wrong or de-ordered data:

- `operation/schema/loaders.py::batch_load_vehicle_from_line` reads `keys[0][1]`, assuming every key in the batch shares the same `spotted_today` filter. Group keys by that filter before the query.
- `batch_load_spotting_count_from_vehicle` (`spotting_count_from_vehicle_loader`) aliases its aggregate on `key[0]` only while the key is `(vehicle_id, Q(date_filter))`, so two date windows for one vehicle in one request collide and return the same count. Alias on the full composite key.
- `incident/schema/loaders.py::batch_load_medias_from_calendar_incident` returns a `set` though the field is typed `List[MediaScalar]`, so media are silently de-duplicated and the through-table `timestamp` ordering is discarded. Return a `list`.
- `CalendarIncidentScalar.last_updated` re-fetches its row, then `.count()` + an ordered slice on `chronologies`: 3 extra queries per node, invisible to `DjangoOptimizerExtension` (the app's N+1 hotspot). Annotate with `Greatest(F("modified"), Max("chronologies__modified"))` or batch.
- `batch_load_location_event_from_event` keeps the last `LocationEvent` row silently, because `event` is a FK, not a OneToOne (see the spotting `LOCATION` entry).

**Root Cause**: Batch keys carry filter state the SQL alias ignores; "ergonomic" `keys[0]` shortcuts; collection type chosen without the ordering contract; resolvers re-fetching per node.
**Fix**: _Not fixed._
**Prevention**: Never index `keys[0]` for per-key state; include the whole key in any SQL alias; type-check loader return shapes against the field type; load-test with `assertNumQueries` and forbid per-node re-fetch in resolvers.

### [2026-08-24] incident / operation: duplicate `Line ↔ CalendarIncident` join tables — GraphQL field permanently empty

**Problem**: `CalendarIncident.lines` (`related_name="incidents"`, migration `0013`) and `operation.Line.calendar_incidents` are two separate M2M join tables. Admin `filter_horizontal` edits the former; GraphQL `Line.calendarIncidents` reads the latter, so that field is expected to be permanently empty. (`LineAdmin.exclude = ("calendar_incidents",)` only hides the unused side from the Line admin page.)
**Root Cause**: Both sides declared `ManyToManyField` to each other instead of one side using the reverse accessor; `through` was left commented on `Line`.
**Fix**: _Not fixed._ Consolidate on the `Line.incidents` reverse accessor and remove `Line.calendar_incidents`.
**Prevention**: Single source of truth for cross-app M2M; reject duplicate M2M declarations across apps in review or a CI lint.

### [2026-08-24] incident: `CalendarIncidentFilter.date` month off-by-one (bare assert since fixed)

**Problem**: The `month` branch (`incident/schema/filters.py`) does `start_datetime__month__lte = month_exact + 1` (and the same `+ 1` on `end_datetime__month__gte`), assuming a 0-indexed JS month. Range width was also enforced with a bare `assert … <= timedelta(days=60)`: a 500, and stripped under `python -O`.
**Root Cause**: JS month indexing leaked into Python; `assert` used for validation.
**Fix**: _Partly fixed._ `8c0eff5` replaced the `assert` with `GraphQLError("date range cannot exceed 60 days")`. The `+ 1` arithmetic is still there.
**Prevention**: Ban bare `assert` for request validation (repo convention); add filter unit tests for the 60-day boundary and for `month` exact against a known month.

### [2026-08-24] operation: write-API scaffolding references non-existent modules + scalar mismatches

**Problem**: Commented `operation/schema/inputs.py` does `from operation.schema.enums import AssetType`, but that module does not exist (enums live in `operation/enums.py`). `StationInput.internal_representation` is a `StationLine` field misplaced on `Station`; no `VehicleInput` exists. In the read schema, `VehicleType` declares `info: str` while the model field is `description`, and `StationLine.stations` / `StationLine.lines` declare plural lists over singular FKs (`Asset.stations` had the same defect and became `Asset.station` on 2026-10-22, `6ac24b8`).
**Root Cause**: A refactor moved the enums but the inputs stub was not updated; `Station` vs `StationLine` confusion; copy-paste scalar naming.
**Fix**: _Not fixed._ Repoint the import to `operation.enums` or the generated enum; drop/nest `internal_representation`; add `VehicleInput`/`VehiclePartialInput`; rename scalar fields to match the model.
**Prevention**: Keep commented scaffolding importable under `if TYPE_CHECKING`; `ruff check` still covers commented files; generate scalar names from the model.

### [2026-08-24] operation: `StationLine` has no ordinal — lexicographic ordering breaks route order

**Problem**: `StationLine.Meta.ordering = ["internal_representation"]` sorts lexicographically (`KJ10` before `KJ2`) and there is no `order` field, so `Line.station_lines` cannot render travel order for strip maps / "next stations".
**Root Cause**: Missing `OrderedModel` although `django-ordered-model` is already a dependency (used by `incident`).
**Fix**: _Not fixed._ Inherit `OrderedModel` with `order_with_respect_to="line"`, data-migrate `order` from the numeric tail of `internal_representation`, switch the admin to `OrderedTabularInline`.
**Prevention**: Explicit route-order field; never rely on code-string ordering for sequence.

### [2026-08-24] spotting: `LOCATION` payload invariants are unenforced; deletion policy duplicated

**Problem**:

- `spotting_event_value_relevant` governs only station columns (it groups `LOCATION` with the no-station types), so `type=LOCATION` can be saved with no `PointField`; GraphQL `add_event` only creates a `LocationEvent` when a location input is supplied, making the type decorative.
- `LocationEvent.event` is a `ForeignKey`, not a `OneToOne`; the loader keeps the last row silently.
- The deletion rule is expressed twice: `Event.auser_deletion()` raises, while the `deleteEvent` mutation returns `ok=False` with a subtly different 3-day window (`created__gte=now()-3d`).

**Root Cause**: The constraint models station invariants only; FK chosen without uniqueness; policy expressed as a queryset filter in two places instead of one model method.
**Fix**: _Not fixed._ Extend the `CheckConstraint` (or validate in the mutation) to require a `LocationEvent` for `type=LOCATION`; migrate to `OneToOneField` after dedup; hoist the window into `Event.is_within_edit_window()` used by both paths.
**Prevention**: DB-level invariant tests per `SpottingEventType`; `OneToOneField` for 1:1 payloads; one model method for policy.

### [2026-08-24] spotting: `eventsCount` unfiltered

**Problem**: `spotting.schema.resolvers.get_events_count` is a bare `Event.objects.acount()` ignoring `EventFilter`, so a paginated UI shows the wrong total.
**Root Cause**: The count resolver does not reuse the filter `Q`.
**Fix**: _Not fixed._ Pass the filtered queryset into the count (the commented `ListConnectionWithTotalCount` is the intended fix). The `with_most_entries` `IndexError` that used to share this entry is fixed (see Fixed, `0ebb6c7`).
**Prevention**: Derive a count from the same filtered queryset.

### [2026-08-24] common / telegram_provider: JSONB lookups must match the stored shape and be fully qualified

**Problem**: Two ways a JSONB lookup silently matches nothing (the unstamped-outbound-row case is the 2026-09-26 entry above):

- **Types survive into JSONB.** `TemporaryMedia.metadata` stores Telegram `message_id`/`chat_id` as ints, so `Q(metadata__telegram_message_id=source.message_id)` only matches int-vs-int; a stringified id silently matches nothing and `approve()` reports no media awaiting review.
- **Unqualified `message_id`.** `handlers.spot` and `handlers.submit_link` find the inbound `TelegramLogs` row by `payload__message__message_id` with no `__chat__id` filter (unlike `/delete`, `/deletelink`, `/approve`), so message ids, unique only per chat, can bind spotting provenance to another chat's message. `payload` has no DB index (no `Meta`).

**Root Cause**: `JSONField`/`JSONB` lookups preserve the stored Python type and are not schema-checked; nothing enforces that an id lookup includes its scoping key.
**Fix**: _By design / not fixed._ Store native ints and compare with the native type; add the `payload__message__chat__id` filter to `spot`/`submit_link`, a `UniqueConstraint(spotting_event, telegram_log)` and a GIN/expression index on `payload`.
**Prevention**: Always qualify a Telegram `message_id` with `chat_id`; index JSONB lookups used in production queries; add a round-trip test asserting the stored type matches the lookup argument's type.

### [2026-08-24] telegram_provider: `/approve` admin identity needs a linked user + Firebase claim — GOTCHA

**Problem**: `approve()` resolves `common.User` by `telegram_id`, then checks `has_admin_claim`. An admin who never ran `/verify` has no `User` row and is rejected before the claim is consulted.
**Root Cause**: The handler reuses the "verified Telegram user" precondition of the other commands and layers the admin claim on top.
**Fix**: _By design._ Resolve the user first, then call `has_admin_claim`; the import is function-local to avoid an app-loading cycle.
**Prevention**: Document that admin bot commands require a linked `User` (`/verify`) in addition to the Firebase admin claim.

### [2026-08-24] chartography: MTREC task ignores `force`/`triggered_by_id`, and drops corrections

**Problem**: `aggregate_line_vehicle_status_mtrec_task(self, *args, **kwargs)` accepts but ignores `force` and `triggered_by_id`, and no mutation triggers it (the MLPTF task has the kwargs and a mutation). `force` is a dead parameter on both tasks, and `bulk_create(ignore_conflicts=True)` discards corrections. (`SourceCustomLine`'s unreachable admin mapping is in the admin entry.)
**Root Cause**: The MTREC path was not given the same kwargs as the MLPTF path.
**Fix**: _Not fixed._ Give the MTREC task `force`/`triggered_by_id` plus a sibling mutation; wire `force=True` to delete conflicting `Snapshot` rows inside `transaction.atomic()`.
**Prevention**: Mutation parity test for both sources.

### [2026-08-24] chartography: hardcoded PK map + implicit datetime coercion + assert guard

**Problem**: MTREC `short_code_line_ids_map` hardcodes numeric `operation.Line` PKs (`KGL→[2]`, `Komuter→[13,14]`), which rot on reseeding. `Snapshot.date` (a `DateField`) is assigned a `datetime` (`now() - timedelta(...)`), relying on implicit coercion that is timezone-sensitive at day boundaries. `Snapshot.url` is never populated. The shape guard is `assert isinstance(line_ids, list)`, stripped under `python -O`.
**Root Cause**: Seed-data assumptions baked into code; strict validation left as an assert.
**Fix**: _Not fixed._ Always write `custom_line_id` and resolve via the `custom_line__mapped_lines` join seeded by a data migration; use `.date()` explicitly in the defined timezone; raise an explicit exception for an unknown short code; populate `Snapshot.url`.
**Prevention**: Forbid hardcoded PKs; validate external payload shapes with explicit errors, not `assert`.

### [2026-08-24] generic: `GeometricForm` dead `required` + shared-`Meta` mutation + `longitude==0` dropped

**Problem**: In `generic/views.py`, `GeometricForm.required` is `None` (falsy) but `latitude`/`longitude` are built in the parent class body with `required=required` while it is still `None`, so a subclass's `required=False` is never read. Subclasses configure by mutating the parent's shared `GeometricForm.Meta` (e.g. `GeometricForm.Meta.model = Station`; `Meta.widgets={"location": HiddenInput()}` in `incident` but commented out in `spotting`/`operation`), so whether `location` renders hidden depends on import order. `clean()` does `if latitude and longitude`, so a legitimate `longitude==0` (prime meridian) is silently dropped.
**Root Cause**: Class-attribute mutation instead of per-subclass `Meta`; truthiness check instead of `is not None`.
**Fix**: _Not fixed._ Move model/widget config into per-subclass `Meta` or an `__init_subclass__` hook; build the fields in `__init__` from `self.required`; change `clean()` to `if latitude is not None and longitude is not None`.
**Prevention**: Never mutate a parent `Meta`; add a `longitude=0` test case.

### [2026-08-24] generic: `generic/schema` has no `__init__.py`, and `generic/types.py` is dead code

**Problem**: `generic/schema` is an implicit namespace package (no `__init__.py`), and `generic/types.py`'s `Point2D` TypedDicts (`Point2D_SearchField`) are unused. Two earlier defects here are fixed: `WebLocationInput` fields were `Optional[float]` with no default, making the `UNSET` branch in `spotting/schema/schema.py` unreachable (`bb1e519` moved them to `Maybe[float | None] = strawberry.UNSET`), and `generic/tests.py` was empty (it has tests since `c318fd4`). The field-less `GenericScalars`/`GenericMutations`/`PublicSpottingStats` types no longer exist.
**Root Cause**: Incremental scaffolding left incomplete.
**Fix**: _Not fixed._ Add `__init__.py`; promote `Point2D_SearchField` to a real `@strawberry.input` with a shared `Q`-builder for point-radius search (needed by `operation`, `spotting`, `incident`), or delete it.
**Prevention**: Require `__init__.py` for every `schema` package; test that `strawberry.UNSET` branches are reachable.

### [2026-08-24] rosak: `DEBUG=True` swaps Redis for `DummyCache` + disables the introspection guard

**Problem**: Local `DEBUG=True` replaces the Redis cache with `DummyCache`, and the `NoSchemaIntrospectionCustomRule` is added only when `DEBUG=False`, so cache bugs are not reproducible locally. The 2026-09-28 test-env entry shows the inverse (a `DEBUG=False` environment with real Redis), so **check `settings.CACHES` rather than trusting this note**.
**Root Cause**: Dev convenience swallowing the cache layer; the introspection gate is coupled to `DEBUG`.
**Fix**: _Not fixed — by design._ Use a `DummyCache`-aware test harness or run with `DEBUG=False` locally for cache repro.
**Prevention**: CI runs with a prod-like cache; add an integration test toggling `DEBUG`.

### [2026-08-24] rosak: `common/tasks.py` circular import hazard

**Problem**: `common/tasks.py` imports `spotting` and `incident` at module top level (`from incident.models import CalendarIncidentMedia`, `from spotting.models import Event, EventMedia`) while both apps import `common`: a genuine cycle, and the reason most other imports in that file are function-local.
**Root Cause**: The task needs cross-app models but lives in `common`.
**Fix**: _Not fixed._ Lazify the imports or move task ownership to a leaf app.
**Prevention**: Add an import-cycle gate to CI (no `tach.yml` exists in the repo today); prefer lazy string refs and function-local imports for cross-app models.

---

## Fixed

Historical fixes with no live action; kept so the ground isn't re-covered. Full detail in git.

- **2026-12-27** — `telegram_provider`: `/link -v` still matched the start of a vehicle number after `/spot` stopped doing so (`2141a85`), so `-v 4` attached the link to set 41 with a 👍. Both now use `handlers._find_vehicle`. **When a lookup rule changes, change every command that has it.**
- **2026-08-24** — `reporting`: the parked GraphQL drafts imported missing enums, took `user_id` and `reporter_id` from the client and had no permission classes. Replaced on 2026-12-05 (`d768ae1`) by the phase 1a contract, which derives the writer from the request. Votes stay unconstrained on purpose: an append-only log, limited by the fault services. **Never take a user ID from input.**
- **2026-10-21** — `common`: media tasks re-enqueued themselves forever (`time.sleep(2)`, no cap) when their row was missing. Fixed 2026-12-05 (`adf32cc`): screening and convert are queued on commit and return on a missing row, and `add_width_height_to_media_task` uses `self.retry(countdown=2, max_retries=5)`. **A task that waits for a row needs an attempt cap and must never `sleep` inside a worker.**
- **2026-10-21** — `common`: a photo on an anonymous spotting named its reporter. `events { medias { uploader { nickname shortId } } }` returned the uploader of each photo although `reporter` is `null` on the event (the upload task makes uploader and reporter the same user), logged out; `medias`, `media(id)`, `UserScalar.mediaCount` and sorting `medias` by `uploader` gave the same link. Decision F043: the photo stays visible and its uploader is `null` for everyone but the uploader and admins. Both types over `Media` (`MediaScalar`, `MediaType`) take their `uploader` from `uploader_field()` (a fail-silent `PermissionExtension` around `CanSeeUploader`), which asks `viewer_can_see_uploader`: `anonymous_uploader_from_media_loader` (media id to uploader id for media of an anonymous event, one query per request) then `viewer_is_owner_or_admin`. `uploader` is nullable in the schema; `mediaCount` leaves those photos out for other viewers; `MediaOrder` lost `uploader`. A first idea, hiding `EventScalar.medias` behind `self.is_anonymous`, would have crashed: the optimizer defers that column on `events` and the `addEvent` payload is a hand-built dataclass without it, so decide from a loader keyed on the id (`73b1006`). **Gate a relation on every type that exposes it; grep the schema for each type over the model, not for the one query that leaked.**
- **2026-10-21** — `common`: `withMostEntries` raised `IndexError` for a viewer who can see no events, which since the profile gate nulled `publicUser` for every user whose spottings are all anonymous and for a new user's own `user { … }`. It is now nullable and returns `null` for no rows. The profile page also asks `spottingTrends(freeRange: true)`, which failed the same way on an empty range (`date - None`); `get_trends` now falls back to its default start. Pinned by `AnonymousSpottingsOnProfileTests.test_a_profile_with_only_anonymous_spottings_still_loads_for_strangers` and `test_get_user_data_query_profile_aggregates` (`0ebb6c7`).
- **2026-10-21** — `common`: `mediasGroupByPeriod` and its `medias` loader still counted NULL-file rows. `~Q(file="")` compiles to `NOT (file = '' AND file IS NOT NULL)`, which keeps NULL, while `MediaType.get_queryset` hid them, so the year slider could show more photos than the feed lists (dev has none; production unverified). One `FILELESS_MEDIA` filter now serves the feed, the group-by and the loader. The ORM stores `''` for an empty file, so a test needs `aupdate(file=None)` to get a real NULL (`69ecc4e`).
- **2026-10-21** — `rosak`: the per-site cache keyed a GraphQL GET on its URL (response `vary: origin` only), so a signed-in GET (owner or admin view of a profile, with anonymous rows and locations) could be served for ten minutes to anyone using the same URL, and an anonymous answer to the signed-in user. The frontend only POSTs, so it took a manual GET. `vary_on_headers("Firebase-Auth-Key")` around the view in `rosak/urls.py` gives each token its own entry; the tests in `rosak/tests/test_graphql_view.py` run the real cache middleware on a locmem cache. In tests, remove `strawberry_django`'s `DebugToolbarMiddleware` (it is in `MIDDLEWARE` whenever the container runs with `DEBUG=True`) or every GET renders the toolbar (`d9e429b`).
- **2026-10-21** — `common`: `MediaType.createdDate` cost one query per photo. The resolver reads `self.created`, but the optimizer's `.only(...)` only knows the columns the selection names, so `created` was deferred and each node refetched it (`SELECT created, id … LIMIT 21`): the gallery's `medias(first: 24)` ran 25 queries (about 700 ms against about 160 ms for 100 photos) and `media(id)` paid one extra. `@strawberry_django.field(only=["created"])` on `created_date` declares the column; no schema change. Live on the dev DB: `medias(first:24){edges{node{id createdDate}}}` runs 1 query, the same as without `createdDate`. Pinned by `MediaCreatedDateQueryTests` (a page costs the same query count with and without the field, at 3 and at 6 photos) (`64b7435`). **A resolver that reads a model field must declare it with `only=` / `select_related=` / `prefetch_related=`; compare the query count at 1 and at N nodes when adding one.**
- **2026-10-21** — `common`: `medias` and `media(id)` failed on legacy rows with no file. `MediaType.file` is non-null (`DjangoFileType!`), but `Media.file` is `''` on 417 of the 2,856 dev rows (2023-10 to 2024-03, restored from a dump; production unverified; the cause is presumably a failed legacy Imgur write). Any `medias` page containing one returned `data: null` with `Cannot return null for non-nullable field MediaType.file.`, so the gallery stopped at the first such row (offset 650 of `created DESC`: page 7 at 100 per page), and `media(id)` returned `null` plus the same error. `mediasGroupByPeriod` already excluded them (`~Q(file="")`), so the year slider counted 2,439 photos while `totalCount` said 2,856. `MediaType.get_queryset` now excludes `file=''` and NULL rows; strawberry-django applies it on the connection and on relay `resolve_node`, so one hook covers `medias` and `media(id)`, which returns a clean `null` for them. Live on the dev DB: the page that used to fail (`after: arrayconnection:639`) returns 30 photos, a walk of the whole feed (25 pages of 100) has no error, and `totalCount` equals the sum of the year counts (2,439). Making `file` optional with a Discord `url` field would show those photos but is a breaking schema change, so it was not done. Pinned by `MediaByIdQueryTests.test_agrees_with_the_feed_about_which_rows_exist` (updated: `''` and NULL rows are in neither) and `test_the_feed_pages_past_a_row_with_no_file`; fixtures that listed fileless media in the feed now give it a file (`3936a07`). **A non-null field over a nullable column needs a queryset guard, or the first legacy row fails the page.**
- **2026-10-21** — `common` / `telegram_provider`: HEIC kept its GPS. `strip_gps` edits JPEG only and returned anything else unchanged, but the Telegram handler stages any `image/*` document (an iPhone original sent "as a file" is HEIC) and `POST /upload/` accepts any file, so a HEIC's position reached temp storage and the Discord webhook, whose CDN serves it. A re-encode through Pillow would be lossy and the web picker never sends HEIC, so HEIC is now refused at both boundaries: `common.exif.is_heif(data)` (the `ftyp` major brand) makes `GenericUpload` return 400 before anything is stored, and the Telegram `media` handler replies that HEIC photos are not supported (send it as a photo, or export it as JPEG) and stages nothing. PNG, WebP and TIFF are still passed through as received server-side; the web client strips the files it accepts. Pinned by `StripGpsTests.test_is_heif_recognises_heic_by_its_ftyp_brand`, `GenericUploadStripsGpsTests.test_heic_is_refused_and_nothing_is_stored` and `MediaHandlerTests.test_heic_sent_as_a_file_is_refused_and_not_staged` with a few-byte `ftyp heic` stub (`6d8ad08`). **A privacy filter that passes unknown formats through must name the formats it cannot handle at that boundary; whether to refuse them is a product decision, not the filter's.** Reverted 2026-10-21: the owner decided never to refuse an image, so `is_heif`, the 400 and the Telegram reply are gone. HEIC and other non-JPEG uploads are accepted as received and keep their GPS (known, accepted limit); `GenericUploadStripsGpsTests.test_heic_is_accepted_and_stored_unchanged` and `MediaHandlerTests.test_heic_sent_as_a_file_is_staged_as_sent` now pin that.
- **2026-10-21** — `common`: `strip_gps` ran quadratic CPU on a crafted EXIF block. `while _remove_gps_entry(tiff)` rescans IFD0 from slot 0 after every removal, so an IFD0 with N plain tags followed by M GPS pointers (`0x8825`) cost about N x M iterations: 6 to 10 s for a 60 KB JPEG with 2,500 + 2,500 entries, run synchronously from the async `GenericUpload` view, the Telegram handler and the Celery task, so any logged-in user could stall a worker's event loop with a few requests. The loop is now bounded at `MAX_GPS_ENTRIES = 4` removals; reaching the bound raises `ValueError`, which the existing handler turns into "drop the segment" (fail closed, since the segment cannot be shown to hold no position). A real photo has one pointer. Pinned by `StripGpsTests.test_drops_an_exif_segment_with_many_gps_pointers_without_scanning_it_forever` (2,000 + 2,000 entries: returns the plain JPEG in well under a second) and `test_strips_a_few_repeated_gps_pointers` (`45a3075`). **A loop over attacker-shaped input needs a bound that does not depend on the input.**
- **2026-10-21** — `spotting` / `common`: a public profile listed and counted the user's anonymous spottings, so anyone with the profile link (`publicUser(id: <firebase uid>)`, no login) could attribute them to a named user although `reporter` is `null` on the event. `UserScalar.spottings` selected by reporter only, and `spottingsCount`, `favouriteVehicles`, `spottingTrends` and `withMostEntries` filtered `reporter_id` alone. Product decision (F043): an anonymous spotting disappears from a profile's list and numbers for everyone except its owner and admins. `UserScalar` now builds one filter per request, `_events_shown_to_viewer`, that adds `is_anonymous=False` unless `spotting.schema.resolvers.viewer_is_owner_or_admin` is true (the admin claim still comes from `is_admin_from_user_loader`: one Firebase call per viewer per request, none for logged-out viewers or the owner). The list drops the anonymous rows after the shared `spottings_from_user_loader` (the loader is unchanged); the four figures use the filter, so a viewer's list and numbers agree, and the owner's `user { … }` is unchanged. `viewer_can_see_location` now reuses the same helper. Pinned by `AnonymousSpottingsOnProfileTests` (logged-out and other-user viewers get no anonymous row and lower counts; owner and admin get all; one admin lookup per request) and the updated `AnonymousLocationVisibilityTests.test_other_paths_to_an_event_are_gated_too` (`d94380f`). **A profile aggregate is a view of the list: derive both from the same per-viewer filter.** The two follow-ups, `withMostEntries` on an empty view and `Media.uploader` / `mediaCount` for photos of anonymous spottings, are fixed in the two entries above (`73b1006`, `0ebb6c7`).
- **2026-10-21** — `common`: `convert_temporary_media_to_media_task` passed the raw EXIF `DateTime` string (`"2026:10:21 08:30:00"`, colons in the date) to `CalendarIncidentMedia.timestamp`, a `DateTimeField` that rejects it with `ValidationError` ("value has an invalid format"). The `Media` row was already created, and the broad `except Exception` only did `fail_count += 1`, so a phone photo with a capture time never attached to its incident and each retry (cleanup beat, NSFW re-trigger) made another `Media` row and Imgur upload. The tag is now parsed with `datetime.datetime.strptime(value, "%Y:%m:%d %H:%M:%S")` *before* `Media.objects.create`, to a naive datetime (`USE_TZ = False`, `Asia/Kuala_Lumpur`), and a missing, malformed or non-string value becomes `None` without failing the photo. Pinned by `TemporaryMediaConversionTaskTests.test_calendar_incident_photo_gets_the_parsed_exif_capture_time` (valid, garbage and missing `DateTime`; one `Media`, one `CalendarIncidentMedia`, `fail_count == 0`). The branch had never run with a real tag because the earlier tests built their JPEGs without EXIF (`1eab6e7`). **Convert external values before the first write of a multi-step task; build a test fixture with the real-world tag a branch consumes.**
- **2026-10-21** — `common`: `mediasGroupByPeriod(type: YEAR) { year count }` took 42 to 59 s on the dev DB (5 runs, 2,856 media rows, 2,439 with a file) and made `/gallery` server rendering wait on it. The resolver aggregated every id per period with `ArrayAgg`, then built `medias` with `[await loader.load(key) for key in ids]`. Awaiting inside the comprehension dispatches the `DataLoader` after every single key, so nothing batched: 2,440 queries, 19 s of SQL, whether or not the client selected `medias`. The counts are now one `GROUP BY` (`values()` + `Count`, 1 query, 15 to 90 ms in `EXPLAIN ANALYZE` for YEAR to DAY, about 0.25 s end to end under load, the same as `{ __typename }`), and `medias` is a lazy field backed by one batched loader, so only a query that selects it loads media. Output unchanged: `MediasGroupByPeriodTests` runs the old logic as an oracle over fixture data (year, month and leap-day edges, fileless rows, every period type including the year-grouped `WEEK`) and asserts identical results. No cache was added: the query is well under 300 ms, and `DEBUG=True` uses `DummyCache` locally so one could not be measured here (`9f326fd`). **Never `await loader.load()` inside a loop or comprehension; collect the keys and use `load_many` or `asyncio.gather`. A field that is expensive to build belongs in a lazy resolver, not in the parent object.**
- **2026-10-21** — `common`: every uploaded photo kept its EXIF GPS. `GenericUpload` stored the file as received, the convert task forwarded the raw bytes to the Discord webhook (whose CDN serves them) and `Media.file` pointed Imgur at the same staged file, so a rider's position went public even on an anonymous spotting. The client strips nothing under 9 MB and its compressor deliberately re-attaches the EXIF block. `common.exif.strip_gps` now removes only the GPS IFD from a JPEG's EXIF segment, in place: same length, same bytes elsewhere, so pixels, ICC profile, `DateTime`, `Make`, `Model` and `Orientation` are untouched. It runs in `GenericUpload` before the file is staged (every client, old frontends and direct API calls included), in the Telegram `media` handler (images sent as a file keep EXIF), and again on the bytes sent to Discord. PNG, WebP, HEIC, XMP and EXIF thumbnails are not covered, and photos uploaded before the change keep their GPS (see `docs/components/common.md`, "GPS stripping"). Pinned by `StripGpsTests`, `GenericUploadStripsGpsTests`, `TemporaryMediaConversionTaskTests.test_discord_upload_never_carries_gps` and `MediaHandlerTests.test_image_sent_as_a_file_is_staged_without_exif_gps` (`32835a3`). **Privacy-critical bytes must be removed at the boundary that receives them; removing them in one client, or in a worker after storage, leaves every other path open. Edit the EXIF block in place rather than re-encoding the image.**
- **2026-10-21** — `spotting`: an anonymous spotting hid its reporter but not its position. Anonymity was enforced only in `reporter_from_event_loader` (`is_anonymous=False`), so `events(filters: {isAnonymous: true, type: {exact: "LOCATION"}}) { location { location accuracy } }` returned full-precision coordinates to a logged-out caller. `EventScalar.location` now resolves to `null` for an anonymous event unless the viewer is its reporter or an admin (`viewer_can_see_location`); the admin claim is read once per request through `common`'s `is_admin_from_user_loader`. `LocationEvent` is returned by that one field only and `EventFilter` has no location lookup; `AnonymousLocationVisibilityTests` fails if a second path or a location filter appears (`0a830bf`). **Anonymity is per field, not per event: any new field that carries a reporter-linked value (position, photo EXIF, notes) must go through the same gate.** Photos already uploaded keep their EXIF GPS (see the EXIF entry above).
- **2026-10-21** — `spotting`: `report_spotting_today` never sent a digest. `Line.objects.distinct("telegram_channel_id")` raised `ProgrammingError: SELECT DISTINCT ON expressions must match initial ORDER BY expressions` on every run, because `Line.Meta.ordering = ["code"]` led the ORDER BY. The task tests knew: they patched `spotting.tasks.Line` with an `_ordered_line_proxy()` shim "until the task declares it itself", so the suite stayed green while production failed nightly. The DISTINCT ON is intended (lines sharing a route and fleet share one channel and get one digest, for the first line by code), so the task now orders by `("telegram_channel_id", "code")` first, and `Line.telegram_channel_id` is no longer unique (migration `0018`), since the uniqueness made sharing impossible. The shim is gone, so `ReportSpottingTodayTaskTests` runs the real query, including `test_lines_sharing_a_channel_get_one_digest_for_the_first_line` (`6238a77`, `d0a2dd9`). **`.distinct(field)` on a model with `Meta.ordering` needs an explicit leading `order_by(field)`. Never patch around a production bug in a test; fix it or mark the test as an expected failure.**
- **2026-10-21** — `telegram_provider`: in a Celery worker, every send after the first in a process burned its first attempt on `NetworkError: Unknown error in HTTP implementation: RuntimeError('Event loop is closed')` (then succeeded on retry after a 2 s backoff). `async_to_sync` runs each `send_message` call on a fresh event loop and closes it, but `get_ptb_application()` cached the lazily built PTB app process-wide, and its httpx pool stays bound to the loop it was opened on. The lazy app is now cached per event loop in `utils._lazy_application`, apart from the lifespan's `apps.ptb_application` (`4a0ae91`). Pinned by `GetPtbApplicationTests.test_rebuilds_the_lazy_app_on_a_new_event_loop`. **An asyncio client cached across `async_to_sync` calls outlives its loop; key the cache by the running loop.**
- **2026-10-21** — `spotting` / `telegram_provider`: `report_spotting_today` (beat 00:00 local) passed `date.today() - timedelta(hours=12)`, which is `date.today()` (an hours-only `timedelta` is a no-op on a `date`), so the digest summarised the day that had just begun and bypassed the 03:00 service-day cutoff. It now uses `effective_spotting_date(datetime.now(ZoneInfo(TIME_ZONE)))`, which gives the day that just ended for any run before 03:00 (`f408119`). `get_daily_updates` also printed `date.today()` as its heading whatever `spotting_date` it got; the heading is now the spotting date (same commit). Pinned by `ReportSpottingTodayTaskTests.test_on_time_and_late_runs_report_the_day_that_closed` (it replaced `test_midnight_run_reports_the_day_that_just_ended` in `f03d8d8`; patches only the task's own `datetime`; `timezone.now` patches do not move `auto_now_add`) and `GetDailyUpdatesTests.test_heading_is_the_requested_spotting_date`. **Never subtract an hours-only `timedelta` from a `date`; derive a service day from `effective_spotting_date`.**
- **2026-10-21** — `common`: `updateUser(input: {spottingDataPublic: null})` reached the `NOT NULL` column as `Some(None)` and raised `IntegrityError` (surfaced as an error response and a logged traceback). `UserInput.spotting_data_public` is now plain `Maybe[bool]`, so an explicit `null` is a coercion error (`cannot be explicitly set to null`) and omitted still keeps the stored value; the SDL stays `Boolean`. `nickname` is `str!`, so it had no hole. The frontend only ever sends a boolean (`d7890ba`). Pinned by `TestUpdateUserMutation.test_explicit_null_spotting_data_public_is_rejected`. **A `NOT NULL` column takes `Maybe[T]`, not `Maybe[T | None]`, unless `null` has a defined meaning (see `docs/STRAWBERRY_MIGRATION.md`).**
- **2026-10-21** — `telegram_provider`: `TELEGRAM_CLEANUP_DAYS` / `TELEGRAM_HTTPX_TIMEOUT` were read from the environment without conversion, so an env override was a string and `timedelta(days="7")` raised `TypeError` in `cleanup_telegram_logs`. They are now `int(...)` / `float(...)` in `settings.py` like the other numeric settings (`7ff07fa`; `TelegramSettingsEnvTests` reads them in a fresh interpreter). The task itself still does no coercion, by design.
- **2026-10-21** — `telegram_provider`: `parsers.ArgumentParser.error()` raised `ctypes.ArgumentError` (the foreign-function-call exception) and the handlers caught the same class, so it only worked by name coincidence. Both now use `argparse.ArgumentError` (`error()` raises `ArgumentError(None, message)`, so `str(e)` is still the bare message shown to the user) (`ab9f248`). Pinned by the `/spot` and `/link` bad-syntax handler tests.
- **2026-10-01** — `incident`: migration `0031` aborted with `psycopg2.errors.ObjectInUse: cannot ALTER TABLE "incident_socialmedialink" because it has pending trigger events` on any database with threaded links, so it was never recorded and the app served tree code against a `0030` schema (`column incident_socialmedialink.position does not exist`, the staging outage). `parent`/`thread` are `DEFERRABLE INITIALLY DEFERRED`, so the re-parenting `UPDATE` in the `RunPython` queued trigger events that fire at COMMIT while the next operation was DDL (`RemoveField(thread)` forward, `RemoveField(position)` reverse). Each half now ends with `SET CONSTRAINTS ALL IMMEDIATE` and `ExecutorRoundTripTests` replays the migration over a threaded row. **A data migration touching a deferred FK must flush queued checks before same-transaction DDL.**
- **2026-10-01** — `incident`: the nine vote mutations returned `GenericMutationReturn(ok=True)`, so the client projected the new score itself and raced its own echo plus other voters (the indicator "updated weirdly" and snapped back). They now return `VoteMutationPayload` (`ok` retained + `userVote`/`voteScore`/`upvotes`/`downvotes`) from one aggregate round-trip. The retype is breaking per graphql-core, so it is named in `EXPECTED_ACCEPTED_BREAKING_CHANGES` (15 entries) with a `_CHANGED_TYPE` description shape in the anti-rot test. **A mutation that changes a displayed aggregate must return the new value.**
- **2026-09-28** — `incident`: the X webhook read `includes` from the wrong envelope level (`payload.includes` instead of `data.includes`), so every real delivery was dropped; `_expansion_containers` now checks `data` first (`3f1723f`). Build webhook fixtures from a real captured body or the vendor schema, never by hand.
- **2026-09-28** — `incident`: `html.unescape` is applied once in `official_posts.tweet_to_raw_post`, so all ingest paths store decoded text while `RawPost.raw`/`raw_payload` stay encoded for export fidelity (`e099157`).
- **2026-09-26** — `incident`: auto-ingested `PENDING_APPROVAL` links no longer leak into the public feed (`exclude(is_automated=True, status=PENDING_APPROVAL)`); the exclusion stays scoped to `is_automated` so community pending rows remain visible. Approval: console queue or Telegram `/approve` (`a2f92ea`). Official ingestion now auto-publishes, so the exclusion is a defensive net for legacy rows.
- **2026-09-24** — `rosak`: `has_admin_claim` catches only `auth.UserNotFoundError` and returns False; other Firebase errors still propagate (`6a8f25e`).
- **2026-09-24** — `rosak`: a `rosak/tests.py` module shadows the `rosak/tests/` package and aborts discovery; use a `test_*.py` name (`bc45bf1`).
- **2026-09-24** — `operation`: `LineAdmin.exclude = ("calendar_incidents",)`; the auto-rendered M2M fetched every incident and was `blank=False` (`6ab47e8`).
- **2026-09-24** — `telegram_provider`: `/spotting_today` used the spotting enum's `NOT_IN_SERVICE` on `operation.Vehicle.status`; now `VehicleStatus.OUT_OF_SERVICE` (`6075118`).
- **2026-09-22** — `spotting`: Firebase credential bind-mounted from a nonexistent path made Docker create a root-owned directory; mount `${HOME}/…` and fail fast in `SpottingConfig.ready()` (`46cfde5`).
- **2026-09-22** — `compose`: `celerybeat`'s explicit `volumes:` replaces the YAML anchor's list (no deep merge for sequences); re-declare the credential mount (`2acbbc2`).
- **2026-09-22** — `incident`: `bucket_hourly` stopped at the current hour; it now returns all 24 service-day buckets, or `[]` when the line has no report in the day (`e1c64e1`).
- **2026-09-16** — `incident`: submitter link edits force `PENDING_APPROVAL` and are own-links-only, admin edits keep status, and an omitted `incident_id` preserves the association while an explicit `null` detaches it (`8bc4847`).
- **2026-09-16** — `telegram_provider`: with uploads disabled, `handlers.media` records the `TemporaryMedia` row (`metadata["uploads_disabled"] = True`) instead of dropping it; gate publication, not ingestion (`0882c80`).
- **2026-09-13** — `incident`: migrations `0015`/`0016` backfill pre-existing rows to `LIVE`; the `DRAFT` default governs only rows created afterwards (`038d23b`).
- **2026-09-12** — `common`: video conversion branches on `metadata["mime_type"]` and skips PIL/EXIF instead of raising `UnidentifiedImageError` (`82addcc`).
- **2026-09-12** — `rosak`: regenerate `rosak/tests/snapshots/schema.graphql` whenever GraphQL fields or types change (`0ff57ec`).
- **2026-08-24** — `common`: NSFW moderation re-enabled for non-trusted uploads, trusted clearance preserved (`1e2a421`). It stayed ineffective until 2026-12-05, because the task's `is not` check skipped every upload (see the screening entry under Traps).
- **2026-08-24** — `common`: `get_default_start_time()` uses `date.replace()` so YEAR/MONTH/WEEK no longer raise `AttributeError` (`bb1e519`).
- **2026-08-24** — `incident`: `StationIncident`'s `UniqueConstraint` gained `condition=Q(is_last=True)`, matching `VehicleIncident` (`1e2a421`).
- **2026-08-24** — `spotting`: `markAsRead` un-gated from `IsAdmin` to `IsLoggedIn` (`1e2a421`).
- **2026-08-18** — `generic`: `GeoMultiPoint` no longer reuses the `GeoLineString` GraphQL type name (`c318fd4`).

---

*Sources: `docs/APPS.md` § Known Defects & Traps; `docs/components/*.md`; git history.*
