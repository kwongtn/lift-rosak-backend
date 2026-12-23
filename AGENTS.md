# AGENTS.md — rosak_backend

Django 5.2 + Strawberry GraphQL backend for the MLPTF/LRT community platform.
**This repo is backend-only.** The Angular SPA at `community.mlptf.org.my` lives in a
separate repository (`../rosak_firebase`) and only consumes `POST /graphql/` — never add
frontend code here. Stack inventory and versions: [techstack.md](techstack.md).

OKF knowledge bundle at `../okf_bundle/`: `okf lookup <Name>` for concept context,
`okf lookup --type <Type>` to filter, `../okf_bundle/SUMMARY.md` for the knowledge map.

---

## ⚡ Quick Commands

Everything runs through Docker Compose — the only path that provides PostGIS, Valkey and
nginx together. Run `manage.py` inside the `app` service, never on the host.

```bash
# Dev stack (web/nginx :8000 → app/granian :8001; db, timescaledb, valkey, celeryworker, celerybeat)
docker compose up --build          # add -d to detach
docker compose logs -f app         # tail the API
docker compose down                # stop
# accept sign-ins from the local Firebase emulators (`npm run emulators` in rosak_firebase)
docker compose -f docker-compose.yml -f docker-compose.emulators.yml up

# Django management (prefix everything)
docker compose exec app python manage.py <cmd>
docker compose exec app python manage.py check          # Granian does not run system checks
docker compose exec app python manage.py shell_plus     # django-extensions
docker compose exec app python manage.py createsuperuser

# Database migrations
docker compose exec app python manage.py makemigrations
docker compose exec app python manage.py migrate
docker compose exec app python manage.py makemigrations --check --dry-run  # CI gate
./dev_permissioner.sh              # ALWAYS after makemigrations — self-elevates into the container (works as non-root)

# Tests — single-run, no watch mode
docker compose exec app python manage.py test --keepdb   # serial; --parallel crashes with TypeError: cannot pickle 'traceback' object (see MISTAKES.md)
docker compose exec app python manage.py test spotting.tests --keepdb   # one app
docker compose exec app python -m pytest tests/incident -q              # pytest-style tree under tests/

# Lint & format (ruff is the enforced gate; run before every handoff)
ruff check . --fix
ruff format .
pre-commit run --all-files

# Celery (already running in compose; for manual invocation)
docker compose exec app celery -A rosak.celery_app worker -l INFO -c 2
docker compose exec app celery -A rosak.celery_app beat -l INFO
```

**Testing:** bare `manage.py test` does **not** collect the top-level `tests/` tree (see
MISTAKES.md); run it with `pytest` (installed in the app container, not pinned in
`requirements*.lock`) or by full dotted module label. Those async tests commit rows
outside the test transaction, so **after any pytest run, run `manage.py test` WITHOUT
`--keepdb`** — a kept test DB then fails with ~47 errors. No tox/coverage.
**`ruff check` + `manage.py check` + `makemigrations --check` + full serial test suite
are the verification gate.** Add tests for new behavior in the same change.

---

## 🏛️ Architecture & Component Pointer

Django on PostGIS (GeoDjango), exposing a **single async GraphQL endpoint** built with
Strawberry GraphQL / strawberry-graphql-django. The root `Query`/`Mutation` are assembled
by _multiple inheritance_ in [rosak/schema.py](rosak/schema.py), so there is no routing
layer. Auth is Firebase bearer-token → lazily `get_or_create`'d `common.User` in
[rosak/context.py](rosak/context.py), with per-request DataLoaders and three Strawberry
permission classes (`IsLoggedIn` / `IsAdmin` / `IsRecaptchaChallengePassed`,
[rosak/permissions.py](rosak/permissions.py)). Async work is Celery + Valkey with **all
periodic jobs declared centrally** in [rosak/celery.py](rosak/celery.py); served by
Granian ASGI behind nginx.

**Do not guess at component interfaces.** Read the docs first:

- **[docs/APPS.md](docs/APPS.md)** — component registry, topology diagram, the cyclic
  dependency graph, the beat-schedule table, and a **Known Defects & Traps** table.
  Read the traps table before debugging anything that looks broken; it probably is,
  and is already catalogued.
- **[docs/components/](docs/components/)** — one doc per app (`operation`, `common`,
  `spotting`, `incident`, `chartography`, `telegram_provider`, `generic`, `reporting`,
  `mlptf`): real interface, dependencies, **designed extension points**.
- Also: [docs/privacy-implementation.md](docs/privacy-implementation.md) (public-profile
  privacy contract).

Orientation: `operation` is the reference-data hub everything FKs into; `common` is the
substrate (identity, media pipeline, `get_trends()` analytics); `generic` is a table-less
shared kernel with zero migrations.

---

## 📏 Non-Negotiable Code Conventions

**Module boundaries**

- No tach config is checked in; the cross-app import graph is documented in
  [docs/APPS.md](docs/APPS.md) (dependency graph shape). Consult it before adding any
  import between apps.
- The graph is already heavily cyclic. Break new cycles with **lazy string model
  references** (`"operation.Vehicle"`) or function-local imports — never a new
  module-level cross-app import.
- `django_cleanup` must stay **last** in `INSTALLED_APPS`.

**GraphQL / Strawberry**

- Optional input fields use `strawberry.Maybe[T | None]` (tri-state: omitted /
  `Some(value)` / `Some(None)`); house default is `= strawberry.UNSET`. Check with
  `if input.field:` (omitted is falsy, `Some` is always truthy), then read
  `input.field.value`. Semantics and traps:
  [docs/STRAWBERRY_MIGRATION.md](docs/STRAWBERRY_MIGRATION.md).
- New root fields go on the per-app `*Scalars` / `*Mutations` mixin, not on `rosak/schema.py`.
- New DataLoaders: add one key to the app's `*ContextLoaders` dict and register it in
  `rosak/context.py`. Resolvers that fan out to related rows **must** use a loader —
  the optimizer cannot see manual re-fetches.
- Enum fields must use `TextChoicesField` (django-choices-field). A plain
  `TextField(choices=...)` renders as `String` in the schema, not an enum.
- Resolvers are `async`; never call the sync ORM from one without `sync_to_async`.

**Database & migrations**

- PostGIS is required — geometry fields use `django.contrib.gis`.
- Never edit an applied migration. Add a new one.
- Data migrations must be reversible or explicitly declare `migrations.RunPython.noop`.
- Run `./dev_permissioner.sh` after any container-generated migration.

**Celery**

- New periodic work goes in `rosak/celery.py`'s `beat_schedule` — **never** a local
  schedule. `autodiscover_tasks()` means a new `tasks.py` needs no registration.
- Retries must be bounded. Unbounded retry-with-sleep loops pin a worker (see
  the unbounded media-task re-enqueue row in the `docs/APPS.md` traps table).

**Error handling & typing**

- **Never use bare `assert` for validation or request guarding.** It is stripped under
  `python -O` and surfaces as a 500, not a validation error. Raise an explicit
  exception or a Strawberry error. Existing `assert`s (`chartography/tasks.py`,
  `rosak/asgi.py`) are known defects, not precedent to copy.
- Type all new function signatures; `mypy` is configured with the Strawberry plugin
  ([mypi.ini](mypi.ini)).
- Line length 88, `E501` ignored, max mccabe complexity 18 ([.ruff.toml](.ruff.toml)).
  Ruff is authoritative — the stale black/flake8 hints in `.vscode/settings.json` are not.

**Local-vs-prod gotcha:** `DEBUG=True` swaps the Valkey cache for `DummyCache` and opens
GraphQL introspection (it is blocked otherwise). Cache-related bugs will not reproduce
locally.

---

## 🔄 Workflow & Execution Rules

**Explore → Plan → Code → Verify.** For any change touching more than one file:

1. **Explore** — read [docs/APPS.md](docs/APPS.md) and the relevant
   `docs/components/*.md` before opening source. Check the traps table.
2. **Plan** — state the file list, the migration impact, and any cross-app import
   boundary the change crosses. Get agreement _before_ editing. Do not start multi-file
   edits from an implicit plan.
3. **Code** — smallest change that satisfies the request. Prefer the documented
   extension point over new plumbing.
4. **Verify** — never declare a task complete without running:
   `ruff check . --fix && ruff format . && docker compose exec app python manage.py check`
   plus `makemigrations --check --dry-run` if models changed, and the relevant tests.
   Report failures with their output; never claim a skipped step passed.
   - **After** verification passes, the agent MUST perform the documentation
     updates in **📝 Documentation Maintenance Rules** below. Do this
     automatically, with no user request needed. A task is not complete until
     its documentation update is committed.

**Context hygiene** — run `/clear` between unrelated features. The first-party apps form
a cyclic import graph; stale context from a previous app causes wrong cross-app
assumptions.

**Secrets** — `secrets.env` and `secrets.dev.env` are local-only. Never commit
credentials, and never echo their contents into logs or output.

**Git commits** — history is conventional-commits (`feat(incident): …`,
`fix(ci): …`). Commit at logical checkpoints — one concern per commit — so the history
reads chronologically and the working tree is never left full of uncommitted changes;
push only when asked. Any AI-assisted commit must append a `Co-authored-by:` trailer
naming the agent **and** the model, e.g. `Co-authored-by: opencode
(opencode-go/deepseek-v4-flash) <noreply@opencode.ai>` or `Co-authored-by: Claude Code
(claude-sonnet-4-5) <noreply@anthropic.com>`. Never attribute AI work to a human co-author.

**Code Definitions** — Never open, grep, or search files inside `.venv` or `node_modules`.
For library docs, use the LSP tools or run python introspection directly.

---

## 📝 Documentation Maintenance Rules

**MANDATORY & AUTOMATIC.** Every verified task triggers a documentation update.
Do not wait for the user to ask. History lives in `docs/progress/`; main docs stay
clean.

### When This Runs

After every:

- Completed feature (new behavior, endpoint, field, task, or page)
- Bug fix, regardless of size
- Resolved TODO, or a completed "Suggested Feature" / "Potential Feature Opportunity"
- Newly discovered defect/trap, or a catalogued trap that was fixed

### Mechanics (in order)

1. **Append to today's progress file** — `docs/progress/<yyyy>/<mm>/<dd>.md`.
   Create the file and any missing parent dirs if absent. Group entries by
   module/feature, with commit references.
2. **Update the LEVEL SUMMARYs** — month level
   `docs/progress/<yyyy>/<mm>/SUMMARY.md`, then year level
   `docs/progress/<yyyy>/SUMMARY.md`.
3. **MISTAKES.md** — if the task discovered a new defect/trap, or fixed a
   catalogued one, add/update the entry at the repo root. Date each entry
   `## [YYYY-MM-DD] Component: Title`.
4. **Remove now-completed items** from the "Suggested Features" / "TODO" /
   "Potential Feature Opportunities" sections of the relevant
   `docs/components/*.md`.
5. **Keep component/main docs clean** — they show only _current_ opportunities,
   never history. History lives in `docs/progress/`.

### Templates

Progress entry — `docs/progress/<yyyy>/<mm>/<dd>.md`:

```markdown
## [YYYY-MM-DD] <module/feature>

- <what changed> (`<commit>`)
- <verification / test note>
```

MISTAKES.md entry:

```markdown
## [YYYY-MM-DD] Component: Brief Title

**Problem**: What went wrong
**Root Cause**: Why it happened
**Fix**: What was done (commit ref if applicable)
**Prevention**: How to avoid in future
```

**A task is not complete until its documentation update is committed.**
