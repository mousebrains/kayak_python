# Drills

A drill runs a runbook procedure for real, with the runbook in front of you
rather than from memory, and records what didn't match. These replace the
production-discipline plan's deploy drill (3.5, which assumed a staging host
that no longer exists) and are its recovery drill (4.4). Run each at least once
a year, and again after any change to backups, deploys or the host. Add a row
to the log at the end every time, including the runbook fixes the run produced.

Drills that read or copy the live DB run outside the pipeline (:10–:26) and
hourly-backup (:34–:45) windows, and never write `/home/pat/DB`.

## 1. Recovery from the off-site backup, into scratch

**Proves** that the newest `gdrive-crypt:` copy downloads, decrypts, decompresses
and passes `integrity_check`, and that the site rebuilds from it. **Who:** anyone
with a shell on the host as `pat`, which holds the rclone config.

```bash
D=/home/pat/drill-$(date -u +%Y%m%d); install -d -m 700 "$D/out"
B=$(rclone lsf gdrive-crypt: --files-only | sort | tail -1)
rclone copy "gdrive-crypt:$B" "$D/" && gunzip -t "$D/$B" && gunzip "$D/$B"
sqlite3 "$D/${B%.gz}" 'PRAGMA integrity_check;'                    # ok, ~50 s
L=/opt/kayak/current/venv/bin/levels; DS=$(readlink -f /opt/kayak/current)/dataset
DATABASE_URL="sqlite:///$D/${B%.gz}" OUTPUT_DIR="$D/out" DATASET_DIR="$DS" "$L" build
find "$D/out" -name '*.html' | wc -l                               # = live docroot's
for t in reach gauge source editor; do                             # = live counts
    echo "$t $(sqlite3 "$D/${B%.gz}" "SELECT count(*) FROM $t") $(sqlite3 'file:/home/pat/DB/kayak.db?mode=ro' "SELECT count(*) FROM $t")"
done
rm -rf "$D"                                                        # the copy holds editor PII
```

In split mode (separation C) kayak.db has no `editor` table, so drop it from the
loop above and drill the editor database too: the newest off-site
`editor-backup-*` copy, the same way, comparing its `editor` count with
`/home/pat/DB-web/editor.db`.

**Passes** when `integrity_check` says `ok`, the page count matches
`/var/cache/kayak/docroot`, and the metadata counts match live. Live will have
*fewer* observations than the backup for the same period, because `decimate`
thins rows past 30 days every night.

## 2. Disaster recovery without the host

**Proves** the backups are recoverable when the VPS is gone. **Who:** Pat. It
needs the rclone crypt passphrases from 1Password ("Kayak backup encryption
(rclone crypt)") and a Google sign-in. On the test VM (`ssh levels-mac`) or any
fresh Debian box: install rclone, rebuild the config per
`docs/offsite-backup.md` "Recover from a lost rclone config", then run drill 1's
steps there, skipping the comparison with the live counts.

## 3. Alert chain

**Proves** a failed unit reaches you by email and ntfy. **Who:** Pat (sudo, and
the notifications arrive on your devices).

```bash
sudo systemctl start kayak-fail-test.service          # always fails, by design
journalctl -u 'kayak-notify-failure@*' --since '5 min ago' --no-pager
```

**Passes** when both the email to the operator address and the ntfy push arrive
within a minute or two, naming `kayak-fail-test.service`.

## 4. Deploy rollback

**Proves** that `kayak-deploy` undoes a failed activation. CI runs this on every
PR: the slow tests in `tests/test_scripts/test_kayak_deploy.py` deploy twice and
make the second fail its health check. They then check that rollback restores
the symlink, the DB, the runtime config, the docroot, and the web snapshot when
`WEB_DB_PATH` is set. A live rehearsal belongs on the test VM, never prod:
deploy with `HEALTH_URL` pointing at a closed port, and check the same things.
**Who:** Pat, since the VM runs on your Mac.

## 5. In-place restore

`docs/operations.md` § Restore swaps the live DB from step 2 on. Rehearse those
steps on the test VM with a copy of a backup, not on prod. **Who:** Pat.

## Known gaps

Found while preparing the 2026-11-28 drills.

- **Deploys don't stop PHP-FPM.** `kayak-deploy` quiesces the `kayak-*` units
  but not PHP-FPM, so editor writes made during a deploy can land between its
  pre-activation backup and a rollback's restore, and then be lost. Once
  separation C moves the editor tables into `editor.db`
  (`docs/PLAN_db_split_web_readonly.md`), a rollback restores only river data
  and this goes away.
- **The off-site copy can be up to a week old.** On 2026-11-28 the newest was
  from 2026-11-22. The hourly and weekly copies are on the host itself, so they
  don't survive losing it.

## Log

| Date | Drill | Run by | Result | Notes |
|---|---|---|---|---|
| 2026-11-28 | 1 | Claude, Pat approved | Pass | `backup-20261122T111801Z.db.gz` (190 MB): fetch 9 s, decompress 5 s, `integrity_check` ok in 50 s. The rebuild gave 42 pages, matching live's 42. Reach 432, gauge 237, source 340, editor 11 and schema 0079 all matched live. Runbook fixes from the run: `/tmp` is a 964 MB tmpfs, and both restore procedures staged the 1 GB DB there; the restore didn't stop PHP-FPM or the editor timers; it didn't set the restored file's permissions; and its two copies had drifted. They're now one procedure, in `docs/operations.md` § Restore. Re-run afterwards with this doc's drill-1 block verbatim: the same results, 3 min 44 s end to end. |
