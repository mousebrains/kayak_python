# PLAN: split the editor tables out so the web tier can't write river data

Status: **design settled 2026-11-28**: spike items 1–2 done 2026-11-27 (results in §4), open questions resolved (§10), option (b) chosen with hourly backups trimmed to pay for its disk. Implementation proceeds in the stages of §11. Written 2026-11-27 as part of the hardening
review (branch `hardening/2026-11-27`), as phase C of the "wider separation":

- A: PHP-FPM runs as a dedicated user, `kayak-web` (done, `521c434`).
- B: PHP executes from the root-owned release, not the docroot (done).
- C: this document.

## 1. Problem

The PHP-FPM user can write the whole SQLite database
(`/home/pat/DB/kayak.db`, about 1.0 GB). PHP has to write, because the editor
feature stores accounts, sessions, magic links, proposals and the mail counter
in the same file as the river data. The effect is that any PHP-level bug, from
a missed escaping all the way to code execution, can rewrite the river data
itself: `observation` and `latest_*` (levels and flows), `reach`, `gauge`,
`rating*`, `reach_class` and so on.

For this site that's a safety issue, not just an integrity one. The audience
uses these numbers to decide whether a run is safe to paddle.

**Goal:** the web tier gets no write access to river data at the OS level, not
merely a convention in the code. It keeps write access to the editor data,
which it legitimately owns.

## 2. Facts this design rests on (verified 2026-11-27)

| Fact | Evidence |
|---|---|
| PHP writes exactly six tables: `editor`, `editor_session`, `editor_magic_link`, `change_request`, `change_request_bridge`, `mail_send_log`. It reads river tables but never writes them. | grep of every INSERT/UPDATE/DELETE/REPLACE in `src/kayak/web/php` (the only `UPDATE reach` hit is a comment) |
| **No foreign key crosses** between the river tables and the editor tables. The editor side is `editor`, `editor_session`, `editor_magic_link`, `change_request`, `change_request_attachment`, `change_request_bridge`, `edit_history`, `mail_send_log`. `change_request.target_id` and `edit_history.target_id` are polymorphic integers, not FKs. | FK listing of `src/kayak/db/models.py` |
| The editor side is tiny: about 40 rows in total (editor 11, session 5, magic_link 5, change_request 9, bridge 2, edit_history 2, attachment 0, plus `mail_send_log`). | row counts on the live DB |
| The Python users of editor tables are `editor_bridge` (worker, CLI), `editor_retention`, `delete_editor`, `export_editor` and `seed_maintainer`. The bridge worker touches only editor-side models. | imports in `src/kayak/editor_bridge/*`, `src/kayak/cli/*` |
| River-data writers all run as `pat`: the pipeline, decimate, fetch, deploy (migrate/sync) and backups. | systemd units |
| Both engines open the DB in WAL mode and set `busy_timeout=30000`. **PHP runs `PRAGMA journal_mode=WAL` on every connection.** | `includes/db.php:55`, `db/engine.py:24` |
| SQLite is 3.46.1 in both the CLI and PHP. | `sqlite3 --version`, `SQLite3::version()` |
| Table names are unique across the two groups, so unqualified names still resolve once the editor DB is `ATTACH`ed. | schema |

## 3. Target layout

```
/home/pat/DB/kayak.db          river data     writers: pat (pipeline, deploy, decimate)
                                               web:     READ-ONLY (see §4)
/home/pat/DB-web/editor.db     editor data    writers: kayak-web (PHP) + pat (bridge,
                                               retention, delete/export, seed)
```

- **Separate directory for `editor.db`.** In SQLite, write permission on a
  *directory* lets a process create, delete and rename files in it, including
  the river DB and its `-wal` file. `kayak-web` therefore gets `rwx` on
  `DB-web/` only, and no write on `DB/` or on `kayak.db*`.
- **The editor DB is the PII database.** It holds emails, session hashes and
  IPs. Backups and retention must treat it that way; see §7.

## 4. Read-only access to the river DB: the decision that needs a spike

In WAL mode a reader normally needs **write** access to the `-shm` file, and
SQLite deletes `-wal`/`-shm` when the last connection closes. So "read-only
permission plus WAL" doesn't just work. There are three options:

**(a) WAL with read-only `-shm`.** Since SQLite 3.22 a reader without write
access to `-shm` can still open the DB if `-wal` and `-shm` exist, using
heap memory for the WAL index.
- **Problems:** the files vanish between pipeline runs unless a writer keeps
  them alive, for example by holding a long-lived connection or opening with
  `SQLITE_FCNTL_PERSIST_WAL`, which Python's `sqlite3` doesn't expose. Every
  read also rebuilds the index from the WAL. The edge cases are fiddly.
- **Verdict:** possible, but brittle.

**(b) Immutable published snapshot (recommended).** After each pipeline run,
a pat-owned step writes a consistent copy with
`sqlite3 kayak.db ".backup /var/cache/kayak/web.db.tmp"` (online and
consistent), then `mv` swaps it into place atomically. PHP opens
`file:/var/cache/kayak/web.db?immutable=1`.
- **Benefits:** `kayak-web` needs only read access to one file, and takes no
  locks and runs no WAL machinery. A crashed or compromised PHP worker can't
  even contend with the pipeline for locks.
- **Freshness:** the web reflects the DB as of the last publish. The site is
  already built hourly from the same pipeline run, so publishing at the end of
  each run adds no visible lag. This needs checking against any PHP page that
  shows sub-hourly data. As far as I know, all observation data arrives
  through the hourly pipeline, but that has to be confirmed.
- **Cost:** about 1 GB copied per pipeline run. Two mitigations: publish only
  the tables PHP reads (most of the size is `observation`, which PHP does
  read), or copy only when something changed. Measure the `.backup` time and
  I/O before committing to this.
- **Swap safety:** PHP opens a connection per request, so a swap affects only
  new requests. Old file descriptors keep the old inode alive until those
  requests finish.

**(c) Rollback-journal mode for `kayak.db`.** Readers then need only read
access. However, the pipeline's long write transactions would block readers at
commit, and readers would block the writer, so the 1-hour pipeline and web
reads would contend. **Verdict:** not recommended.

**Spike results (2026-11-27, live host, 2 vCPU / 1.9 GB RAM, ext4):**

| Measure | Result |
|---|---|
| `.backup` of the live 1.05 GB DB, right after a pipeline run, `ionice -c3 nice -n19` | **3.3 s** wall, 10 MB peak memory |
| `PRAGMA quick_check` on the snapshot | `ok`, but **27.7 s**. Too slow to run on every publish; once a day is enough |
| Atomic `mv` into place, then `?immutable=1` open | works (7,210,427 observations, newest 01:10 UTC) |
| Memory available before / after | 1251 MB / 1268 MB, so no lasting pressure |
| Page cache before / after | 917 MB / 1347 MB (+430 MB) |

Caveats:
1. **The 3.3 s is a best case.** The source was fully cached from the
   pipeline run, and the 1 GB write went to the page cache, to reach disk
   later. Each publish really writes about 1 GB to disk, roughly 24 GB a day
   at the hourly cadence.
2. **The snapshot crowds the page cache.** The extra +430 MB of cache is
   reclaimable, but on this 1.9 GB host it competes with nginx, PHP-FPM and
   the live DB for cache, so the first web requests after a publish may be
   slower.
3. **`.backup` copies the source's WAL mode.** A read-only open then left
   stray `-shm`/`-wal` files next to it. The publish step must run
   `PRAGMA journal_mode=DELETE` on the temporary copy before the `mv`, so no
   reader ever needs `-shm`.

Given (1) and (2), prefer a **reduced snapshot**: only the tables and columns
PHP reads, built by `ATTACH` + `CREATE TABLE ... AS SELECT`, or by
`VACUUM INTO` of a filtered copy. Alternatively, publish only when the
pipeline actually wrote new rows. Measure the reduced size before deciding.

PHP semantics (spike item 2), verified with PHP 8.4 / SQLite 3.46.1. Open the
connection **read-write**, with only `main` marked read-only via the URI
`file:<snapshot>?mode=ro&immutable=1` and `PDO::SQLITE_OPEN_READWRITE |
SQLITE_OPEN_CREATE | SQLITE_OPEN_URI` (0x40). Then:
- unqualified reads of river tables work;
- `ATTACH` editor.db read-write works;
- `BEGIN IMMEDIATE` plus an editor insert works (the `mail_quota_take()`
  pattern), and so do PDO transactions;
- a cross-DB join (editor row to river row) works;
- a river read inside an editor transaction works;
- **a write to a river table fails** ("attempt to write a readonly
  database"), and the snapshot's sha256 is unchanged;
- `PRAGMA journal_mode=WAL` on `main` silently stays `delete` with no error,
  but `db.php` should target `ed` explicitly.

**Pitfall found:** opening the whole connection with
`SQLITE_OPEN_READONLY` makes attached databases read-only too, so every
editor write fails. The read-only marking must be per database (URI
`mode=ro`), never on the connection. (Superseded: PHP can't use URIs under
`open_basedir`; see "3b corrected" in §5. The snapshot is read-only on disk
instead.)

**Spike to run first** (half a day; items 1 and 2 done, see above):
1. Time `.backup` of the live DB to `/var/cache/kayak` and measure the I/O.
2. Prove that PHP can open `?immutable=1` together with `ATTACH editor.db`
   read-write, and that `BEGIN IMMEDIATE` (used by `mail_quota_take()` and
   `issue_magic_link`) works when `main` is immutable. SQLite takes write locks
   only on the databases a transaction writes, but this must be confirmed.
   If it fails, PHP needs two PDO handles (river read-only, editor read-write)
   instead of one handle with `ATTACH`.
3. Confirm no PHP code path writes to river tables. A test can enforce this by
   opening `main` read-only, so any such write fails.

## 5. Code changes

**PHP** (`includes/db.php`, plus anything that opens PDO directly):
- Open `main` = the river snapshot, read-only/immutable.
- `ATTACH` `editor.db` as `ed`, read-write. Set `journal_mode=WAL` and
  `busy_timeout` **on `ed` only**. The current unconditional
  `PRAGMA journal_mode=WAL` would fail on a read-only main.
- New config keys: `database_path` (river), `editor_database_path`.
- Queries need no changes as long as table names stay unique, because
  unqualified names resolve across attached databases. Add a test that fails
  if a table name ever exists in both.
- Transactions: every write is to editor tables, so only `ed` is locked. Verify
  per spike step 2.

**Python** (`db/engine.py`, models, migrations):
- Two engines/sessions, or one engine that ATTACHes `editor.db` at connect
  with the editor models declared under schema `ed`. The two-engine version is
  clearer: river code uses `get_session()`, editor code uses
  `get_editor_session()`. The editor users are the five CLI modules and the
  bridge (listed in §2).
- Migrations: a second migration chain and manifest for `editor.db`
  (`src/kayak/data/db/editor_migrations/`), with `levels migrate` running both.
  The schema-parity test is split per database.
- `init-db` creates both files.

**Tests:**
- Split the functional-test DB fixture into two files.
- Add a test that a PHP write to a river table fails, because the main
  connection is read-only.
- Keep the existing editor/auth/review suites unchanged; they should pass
  against `ed`.

## 6. Data migration (one time)

The editor side is about 40 rows, so this takes seconds. Steps:
1. Run the usual `kayak-deploy` DB backup.
2. Create `editor.db` from the new editor migration chain.
3. Copy the 8 tables (`INSERT INTO ed.t SELECT * FROM main.t`), then verify the
   row counts.
4. Rename the old tables in `kayak.db` to `zz_migrated_<t>` rather than dropping
   them, so rollback is just switching the config back. Drop them one release
   later.
5. Switch the config: PHP gets both paths; `kayak-web` loses all access to
   `DB/` and gains `DB-web/`.

The deploy order is migrate → build → activate, so this fits the existing
`kayak-deploy` flow as a normal migration step plus the new publish step.

## 7. Operations

- **Backups:**
  - **Hourly and weekly:** must cover `editor.db`. It's small, so back it up on
    every run.
  - **Offsite:** must cover `editor.db`. Consider encrypting it, since it's the
    PII file.
- **Retention, export and delete-editor:** point at `editor.db` only.
- **Publish step:** a new final step in the pipeline unit. Its failure must not
  corrupt anything; the old snapshot simply stays in place. Health check: the
  snapshot's age must stay within N × the pipeline interval.
- **Status page and healthcheck:** report the snapshot age.
- **Docs to update:** `deploy/SETUP.md` (ACLs), `docs/database-schema.md`
  (which DB each table lives in), and the privacy page (no change in substance).

## 8. Rollout and rollback

1. Run the spike (§4) and record the results here.
2. Land the code behind a config switch: `editor_database_path` unset means
   today's single-file behavior. Both modes are tested in CI.
3. Deploy with the switch off, so nothing changes.
4. Run the migration (§6) and turn the switch on.
5. Watch for a week. Then drop the `zz_migrated_*` tables and remove the
   single-file mode.

**Rollback** at any point before step 5: switch the config off. The old tables
are still in `kayak.db`. Editor rows written after the switch would be lost
unless copied back. This is a small, scriptable copy; include it in the
runbook.

## 9. Effort (rough)

| Part | Estimate |
|---|---|
| Spike | 0.5 day |
| Python: two engines, split migrations, CLI repointing | 1–1.5 days |
| PHP: `db.php` and tests | 0.5–1 day |
| Publish step, health check, backups | 0.5 day |
| Migration runbook and rehearsal on a copy of the live DB | 0.5 day |
| **Total** | **about 3–4 days**, most of it test plumbing |

## 10. Open questions, resolved 2026-11-28

1. **Does any PHP page need data fresher than the last pipeline run? No.**
   Only three things write river tables: the hourly pipeline, `decimate`
   (02:32 daily, and it only deletes rows older than 30 days), and deploys
   (`sync-metadata`, the geometry import). `fetch-osmb` writes map-layer files,
   `audit-gauges` writes its own cache DB, and the editor bridge and retention
   jobs write editor tables. So the snapshot is published at the end of each
   pipeline run and of each deploy; `decimate`'s deletions reach the web at the
   next pipeline publish.
2. **Is copying about 1 GB per pipeline run acceptable? Yes, with the hourly
   backups trimmed.** A reduced snapshot saves nothing: by `dbstat`,
   `observation` is 1,041.2 of the DB's 1,047 MB (the next largest table,
   `reach`, is 4.8 MB), and PHP reads `observation`. The full snapshot costs
   about 1 GB of disk steadily and about 2 GB during a publish (the new copy,
   plus the old file until in-flight requests close it). The host has 38 GB,
   21 GB used and 15 GB free; its biggest consumer was the backups, 5.6 GB, with
   24 hourly copies of about 190 MB each. Decision (Pat): build the full
   snapshot, and cut hourly retention from 24 to 12, which frees about 2.3 GB,
   so free space ends up at least where it was. The ~1 GB/h of disk writes is
   accepted.
3. **Should `edit_history` stay on the editor side? Yes.** Nothing outside the
   editor code reads it; the only PHP mentions are comments in `edit.php` and
   `review_logic.php`.

## 11. Stages

Each stage is its own PR, and nothing changes on prod until stage 4.

1. **Groundwork:** this section and §10; hourly backup retention cut to 12.
2. **Publish step:** a pat-run command (the pipeline's last step, and in
   `kayak-deploy` after migrate/sync) writes the snapshot per §4, including
   `journal_mode=DELETE` on the copy before the atomic `mv`. The health check
   and status page report its age. Nothing reads the snapshot yet.
3. **Split:** `editor.db` with its own migration chain; two Python engines;
   PHP opens the snapshot read-only and `ATTACH`es `editor.db` read-write; all
   behind `editor_database_path`, where unset means today's single file. CI
   tests both modes.
4. **Runbook and switch:** the §6 migration rehearsed on a copy of the live DB,
   then run on prod by the operator, with the §8 rollout and a one-week soak
   before dropping the `zz_migrated_*` tables. Also in this stage:
   - Put `WEB_DB_PATH` and `EDITOR_DATABASE_URL` in `/etc/kayak/env`, the
     hand-maintained host env file. The pipeline, the health check and
     `kayak-deploy` (which sources it with `set -a`) all read it. (An earlier
     note here said to add them to `HostConfig`; that was wrong. Both are app
     settings, `KayakConfig` fields, and need no schema change.)
   - Widen the units' `ReadWritePaths`: every `kayak-*` unit runs
     `ProtectSystem=strict`, so the pipeline can't yet write the snapshot
     directory, nor the editor units `DB-web/`. Back up `editor.db` too.
     **Built** (#270): `HostConfig.web_db_dir` and `editor_db_dir`
     drive the unit grants (with systemd's `-` prefix, so they're harmless
     before the split) and PHP-FPM's `open_basedir`, which also had to list
     both; the hourly, weekly and off-site backups cover `editor.db`; and
     `validate-config` checks that the two settings sit inside those dirs.
     So the directories live in `HostConfig` after all, while the two settings
     themselves stay in `/etc/kayak/env`.
   - Create `/var/cache/kayak/web/` and `DB-web/`, with the ACLs of §3 (the
     commands are in the `docs/operations.md` runbook),
     removing `kayak-web`'s write on `/home/pat/DB` and its default ACL.
   - Show the snapshot's age on the status page.
   The runbook is `docs/operations.md` § "Splitting the editor tables out".

## 12. Stage 3 decisions (2026-11-28)

- **Python routing by per-table binds.** With `EDITOR_DATABASE_URL` set,
  `kayak.db.engine.get_session()` binds each editor table to an `editor.db`
  engine; nothing else changes. The five editor modules (bridge worker,
  retention, delete/export, seed) use ORM statements on editor tables only, so
  none needed edits. `init-db` creates each table group in its own file. Tests:
  the editor CLI, worker and model tests run in both layouts
  (`both_modes_session`), where the river DB lacks the editor tables, so a
  statement routed to the wrong file fails with "no such table".
- **No second migration chain yet.** Migrations through 0080 built today's
  editor schema. A test fails if any later migration touches an editor table,
  since `levels migrate` runs against the river DB, which in split mode doesn't
  hold them. The first editor schema change after the split builds the
  editor chain.
- **Three PRs.** 3a, Python split mode (this decision record lands with it).
  3b, PHP: one connection builder, used by production and the test harness,
  that opens the snapshot `?mode=ro&immutable=1` as `main` and `ATTACH`es
  `editor.db` read-write; `emit-config` carries the editor path; CI runs the
  PHP suite in both layouts. 3c, the one-time `levels` command for §6 and its
  runbook.
- **3c as built.** `levels split-editor-db` (`kayak.db.editor_split`) copies
  each editor table into a new editor.db by column name: the live schema
  orders `change_request_bridge`'s columns differently than the models
  (migration 0079 appended `retry_count`), so a positional copy would shift
  values. It verifies every row, runs `foreign_key_check`, then renames the
  originals to `zz_migrated_*`, and on any failure it leaves kayak.db untouched
  and removes the editor.db it created. `--undo` brings editor.db's current
  rows back; `--drop-migrated` drops the leftovers with `secure_delete`. Tests
  run against `tests/fixtures/live_schema.sql`.
- **Until 3b, `EDITOR_DATABASE_URL` must stay unset on hosts.** Python and PHP
  would otherwise write different databases. It's set in stage 4, with PHP's
  switch.
- **3b as built.** `emit-config` writes `editor_database_path` and refuses split
  mode without `WEB_DB_PATH`. `kayak_open_db()` in `db.php` opens `main` with the
  URI `mode=ro&immutable=1`, and attaches editor.db with `mode=rw` so a missing
  file fails instead of being created. Tests run the PHP suite in both layouts:
  functional tests use a read-write connection with editor.db attached, the
  `php -S` integration tests serve the real split connection (the harness
  publishes a snapshot after seeding), and `DbSplitTest` checks its guarantees,
  including that a river write fails and leaves the snapshot's bytes unchanged.
- **3b corrected (2026-11-28).** The URI open above failed on production's first
  request, and stage 4 was rolled back within minutes. Under PHP-FPM's
  `open_basedir`, pdo_sqlite refuses every `file:` URI filename ("open_basedir
  prohibits opening file:..."), and refuses an `ATTACH` whose filename is a bound
  parameter ("not authorized"); no test ran with `open_basedir`, so all passed.
  `kayak_open_db()` now opens both files by plain path, with the ATTACH path as a
  quoted literal and the connection opened `SQLITE_OPEN_READWRITE` without
  `CREATE`. `main` is read-only because the snapshot is read-only to kayak-web on
  disk (the host grants it read only; SQLite opens a file it can't write
  read-only), and split mode refuses to start if the snapshot is writable by the
  PHP process. `immutable=1` is gone: the snapshot is rollback-journal and only
  replaced by a rename, so plain reads need no side files. `Pdo\Sqlite::setAuthorizer()`,
  which could have denied river writes in SQL, is PHP 8.5, not 8.4. `DbSplitTest`
  now runs the connection in a `php -d open_basedir=...` subprocess, and the
  integration server runs under `open_basedir` in both layouts.
