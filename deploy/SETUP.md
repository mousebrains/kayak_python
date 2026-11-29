# VPS Deployment Setup

Deploy kayak on a Hetzner CPX11 (2 vCPU AMD, 2 GB RAM, 40 GB disk) running
Debian 13 (Trixie) with nginx, PHP-FPM, and Let's Encrypt SSL.

Hostnames: `levels.mousebrains.com`, `levels.wkcc.org`

Provision a CPX11 with the Debian 13 image in the Hetzner Cloud Console, add
your SSH key, and connect as `root@<IP>`. All steps below run on that box.

## 1. System packages

Debian 13 ships Python 3.13 and PHP 8.4.

```bash
sudo apt update
sudo apt install -y nginx libnginx-mod-http-headers-more-filter \
    php8.4-fpm php8.4-sqlite3 python3 python3-venv certbot acl
```

`libnginx-mod-http-headers-more-filter` supplies the `more_clear_headers`
directive used by `conf/snippets/levels-common.conf` (§6) — `nginx -t` fails
without it. `acl` is needed for the `www-data` ACL grants in §4.

Verify the PHP-FPM socket path:

```bash
ls /run/php/php8.4-fpm.sock
```

The nginx config expects `/run/php/php-fpm.sock`. Create a symlink so it works across PHP upgrades:

```bash
sudo ln -sf /run/php/php8.4-fpm.sock /run/php/php-fpm.sock
```

## 2. Application user and code

```bash
# Create the application user (the Hetzner cloud image logs in as root)
sudo adduser pat
sudo -u pat mkdir -p /home/pat/.ssh

# Add pat to the adm group so the log-reading timers/scripts work without
# root: kayak-recap reads journald (journalctl --unit kayak-*) and
# kayak_data ops/audit-t30.sh tails /var/log/{nginx/*,fail2ban,auth,mail}.log
# (mode 640, group adm).
sudo usermod -aG adm pat

# Clone as the pat user
sudo -u pat git clone git@github.com:mousebrains/kayak_python.git /home/pat/kayak

# The venv lives at ~/.venv, NOT inside the repo — every kayak-*.service unit's
# ExecStart= invokes /home/pat/.venv/bin/levels. (The §7 sudoers grant does
# NOT — it runs only the root-owned kayak-install-runtime-config wrapper;
# granting sudo on the pat-writable venv binary was the review-3 R1.5 RCE.)
cd /home/pat/kayak
python3 -m venv /home/pat/.venv
/home/pat/.venv/bin/pip install -e .
```

## 2.5 Metadata repo (`kayak_data`) — the data-repo split

The metadata dataset (the `*.csv` + `reaches*.json`) lives in a **separate**
private repo, `kayak_data`, cloned alongside the code repo. Only schema migrations
(`src/kayak/data/db/migrations/`) stay in the code repo. The code finds the clone via
`DATASET_DIR` (§3).

```bash
# Clone the metadata repo as pat
sudo -u pat git clone git@github.com:mousebrains/kayak_data.git /home/pat/kayak_data
```

**Deploy read key.** `scripts/deploy.sh` does a `git pull` of `kayak_data` to fetch
the latest reviewed metadata, so the prod host needs a **read-only** deploy key
scoped to that one repo. Write access is **not** needed: the reverse-sync snapshot
that used to push prod edits back to `kayak_data` was retired in SA-teardown, so
nothing on the host writes to that repo — metadata changes land via reviewed PRs.

```bash
sudo -u pat ssh-keygen -t ed25519 -f /home/pat/.ssh/kayak_data_deploy -N "" -C "kayak-deploy@prod"
# Add /home/pat/.ssh/kayak_data_deploy.pub to kayak_data → Settings → Deploy keys
#   → leave "Allow write access" UNCHECKED (read-only)
sudo -u pat git -C /home/pat/kayak_data config core.sshCommand \
  'ssh -i /home/pat/.ssh/kayak_data_deploy -o IdentitiesOnly=yes'
```

The code repo's CI does **not** read `kayak_data` — it runs against the committed
example dataset (`src/kayak/data/example_dataset`), so no code-CI deploy key is needed (S4b-1).
The former `KAYAK_DATA_DEPLOY_KEY` Actions/Dependabot secrets on `kayak_python`
and their orphaned read-only deploy key (`kayak_python-ci-read`) on `kayak_data`
were removed in the S4b-1 cleanup. The real dataset is validated at deploy time
by `deploy.sh` (`validate-dataset`, step 3.08); engine-pinned pre-merge
validation in `kayak_data`'s own CI is the next slice (S4b-2; see below). The
code repo's `main` is branch-protected — nothing pushes to it except merged PRs;
with the reverse-sync snapshot retired, no automated job pushes to `kayak_data`
either (its `main` is branch-protected once the snapshot timer is confirmed
stopped on prod — SA-teardown-C).

### 2.6. S4b-2 prerequisite — `kayak_data` CI engine credential (planned)

S4b-2 makes `kayak_data`'s CI install the engine **pinned by `dataset.yaml`'s
`engine_test_ref`** and run `levels validate-dataset` (replacing the stdlib
`validate.py`). Both repos are private, so that CI needs a **read-only** credential
to fetch the engine. This is the *mirror* of the now-deleted code-CI key: the
**public** half goes on `kayak_python` (the repo being read), the **private** half
becomes a secret in `kayak_data` (the repo whose CI reads).

> **Status:** already configured on the live setup (2026-06-07) — read-only deploy
> key `kayak_data-ci-read` on `kayak_python`, secret `KAYAK_ENGINE_DEPLOY_KEY` in
> `kayak_data`. The commands below are the **from-scratch** runbook; re-running
> them on the live setup would replace the working key/secret, so only run them on
> a fresh install.
>
> **Dependabot (2026-06-12):** Dependabot-triggered runs read the **Dependabot**
> secret store, not Actions secrets, so `kayak_data`'s Dependabot PRs need their
> own copy of `KAYAK_ENGINE_DEPLOY_KEY` or the required validate gate fails on the
> engine checkout. Configured with a second dedicated read-only deploy key
> (`kayak_data-dependabot-read` on `kayak_python`) installed via
> `gh secret set KAYAK_ENGINE_DEPLOY_KEY --app dependabot -R mousebrains/kayak_data`.

One-time setup:

```bash
# 1. Dedicated read-only keypair (ed25519, no passphrase).
ssh-keygen -t ed25519 -N '' -C 'kayak_data-ci-read' -f /tmp/kayak_engine_ci

# 2. PUBLIC half → kayak_python deploy keys, READ-ONLY (omit -w/--allow-write).
gh repo deploy-key add /tmp/kayak_engine_ci.pub \
  -R mousebrains/kayak_python -t 'kayak_data-ci-read (read-only)'

# 3. PRIVATE half → kayak_data Actions secret (the S4b-2 workflow reads this).
gh secret set KAYAK_ENGINE_DEPLOY_KEY -R mousebrains/kayak_data < /tmp/kayak_engine_ci

# 4. Scrub the local copies (macOS has no `shred`; `rm -P` overwrites).
rm -P /tmp/kayak_engine_ci /tmp/kayak_engine_ci.pub
```

Security notes:
- **Read-only** — a deploy key added without `-w` cannot push; dataset CI only
  needs to *read* the engine. Never grant write.
- The secret is exposed to same-repo PRs but **not** to fork PRs, so the S4b-2
  workflow must use `pull_request` (never `pull_request_target`) and skip the
  credentialed job on forks.
- Scope is one engine repo via one read-only key; it grants no access to the
  canonical WKCC dataset.

Companion S4b-2 setup (done in the S4b-2 PRs, listed here so the picture is
complete): a `kayak_data` `CODEOWNERS` over `dataset.yaml` + `.github/`, branch
protection on `kayak_data` `main` requiring the new dataset-CI check + code-owner
review, and a bump of `dataset.yaml`'s `engine_test_ref` to a contract-current
engine commit so CI enforces the S6.3/S6.4 contract (not the older S6.2 validator).

## 3. Environment file

Create the database directory and the config file at `~/.config/kayak/.env` —
the path `kayak.config` checks first and that every `kayak-*.service` unit
reads via `EnvironmentFile=` (§8). `levels` (Python) reads **`DATABASE_URL`**;
PHP resolves the DB path from `/etc/kayak/runtime-config.json` (written by
`levels emit-config`, §7), falling back to `SQLITE_PATH`. Both must point at the
**same** file, `/home/pat/DB/kayak.db` (outside the repo). The directory must
exist before `init-db` or SQLite fails with "unable to open database file":

```bash
mkdir -p /home/pat/DB /home/pat/.config/kayak /home/pat/public_html

cat > /home/pat/.config/kayak/.env <<'EOF'
DATABASE_URL=sqlite:////home/pat/DB/kayak.db
SQLITE_PATH=/home/pat/DB/kayak.db
OUTPUT_DIR=/home/pat/public_html
DATASET_DIR=/home/pat/kayak_data
SITE_URL=https://levels.wkcc.org
EDITOR_FEATURE=1
EOF
```

Maintainer access to `/edit.php` uses the `ed_sess` editor-session cookie —
sign in via `/login.php` with an email promoted to `status='maintainer'` (see
`levels seed-maintainer`).

## 4. Initialize the database

`init-db` creates the schema and stamps migrations (schema only — the
S1-cleanup removed the former `sources.yaml` seed); `levels sync-metadata` then
loads the states, gauges, reaches,
sources, and `gauge_source` links from the `kayak_data` metadata CSVs (matched by
stable id; `DATASET_DIR`, §2.5), and `import_metadata.py` applies the reach geometry
sidecars (`reaches.json` / `reaches-gradient.json`) that the CSV sync excludes.
Without those links the pipeline's `orphan-check` fails and the site renders
empty, so this order matters:

```bash
cd /home/pat/kayak
/home/pat/.venv/bin/levels init-db
/home/pat/.venv/bin/levels sync-metadata
/home/pat/.venv/bin/python scripts/import_metadata.py
/home/pat/.venv/bin/levels pipeline    # first run — fetches data and generates HTML
```

Verify output was generated:

```bash
ls /home/pat/public_html/*.html
```

**Reach geometry (`reaches.json`).** `reach.geom` is excluded from
`reach.csv` (large, and not regenerable on prod — the DEM/NHD trace stack
is dev-only) and written to `kayak_data`'s `reaches.json`. The
`import_metadata.py` call above applies it on a fresh install. It is
*not* migration-managed — the documented exception to "reach changes go
via a migration" — so a dev re-trace reaches prod like this:

1. dev: re-trace, then `levels recover-metadata --out <scratch>` to regenerate
   `reaches.json`; commit it to `kayak_data`.
2. prod: `scripts/deploy.sh` sees the changed `reaches.json` and runs
   `import_metadata.py --geom-only` automatically.

To apply geometry to the live DB by hand (without re-syncing CSV metadata):

```bash
/home/pat/.venv/bin/python /home/pat/kayak/scripts/import_metadata.py --geom-only
```

**Filesystem access for nginx/PHP (`www-data`).** The pipeline runs as `pat`,
but nginx and PHP-FPM run as `www-data`, which must traverse `pat`'s `0700`
home to reach the docroot and DB. The docroot (`/home/pat/public_html`, created
in §3) is a **real directory** that `levels build` (above) fills with a
self-contained site — HTML plus copied PHP/includes/static. `www-data` reads
**zero repo paths**: PHP-FPM execs only the `public_html` copies (not the repo
`php/`), and the operator status cache it streams via `/_internal/status` lives
at `/home/pat/var/status.html` — outside both the repo and the docroot (so
nginx can't serve it directly; review-3 R2.6). So **no ACL touches
`/home/pat/kayak`** — `www-data` only traverses `/home/pat` to reach the
docroot, DB, and the out-of-repo status cache:

```bash
sudo -u pat mkdir -p /home/pat/var                            # status-cache dir, OUTSIDE the repo (status.html lands here)
sudo setfacl -m  u:www-data:x     /home/pat                   # traverse to docroot/DB/var — NOT into /home/pat/kayak
sudo setfacl -R -m u:www-data:rX  /home/pat/public_html       # read the built site
sudo setfacl -R -d -m u:www-data:rX /home/pat/public_html     # inherit for files build writes
sudo setfacl -R -m u:www-data:rX  /home/pat/var               # operator status cache (out of repo, R2.6)
sudo setfacl -R -d -m u:www-data:rX /home/pat/var
sudo setfacl -R -m u:www-data:rwX /home/pat/DB                # WAL needs write even for read-only pages
sudo setfacl -R -d -m u:www-data:rwX /home/pat/DB
```

**Paired-release cutover (Batch 4C) — the shared docroot ACL.** Once the host
moves to the `kayak-deploy.sh` paired-release layout, the served docroot is no
longer `public_html` but the **shared cache** `KAYAK_DOCROOT`
(default `/var/cache/kayak/docroot`) — a regenerable tree OUTSIDE the immutable
`/opt/kayak/releases/<id>/`, rebuilt in place by both the deploy and the hourly
pipeline. The deployer only `mkdir`s + `chown`s it to the app user (write
access); it does **not** grant web access. So the same recursive **and default**
`www-data` ACL the live `public_html` carries must be applied to the new docroot
*before* setting `SERVING_CUTOVER=yes` — the `-d` default ACL is load-bearing
because `build` mints fresh files/subdirs every run, and without it each newly
built page 403s:

```bash
sudo install -d -o pat -g pat /var/cache/kayak/docroot        # app-writable; deploy also creates it
sudo setfacl -R -m  u:www-data:rX  /var/cache/kayak/docroot   # read the built site
sudo setfacl -R -d -m u:www-data:rX /var/cache/kayak/docroot  # inherit for files each build writes
```

This rides with the rest of the 4C cutover (nginx `root`, FPM `open_basedir`,
and the consumer units' `OUTPUT_DIR`/`ReadWritePaths` all re-pointed to
`$KAYAK_DOCROOT`); the deployer's activation gate refuses until
`SERVING_CUTOVER=yes`, so the intended order is ACL-and-re-point *then* cutover.

**Dedicated PHP-FPM user `kayak-web` (hardening review 2026-11-27).** PHP no
longer runs as `www-data`. nginx stays `www-data` and keeps only what it needs:
read the docroot and connect to the FPM socket. The DB, logs, status cache and
`/home/pat` traverse grants move to `kayak-web`, so an nginx-level compromise no
longer reaches the database. The pool user is set by
`deploy/kayak-fpm-pool-user.conf`, installed as `pool.d/zz-kayak-user.conf` so it
sorts after the package's `www.conf` (a dpkg conffile, left untouched) and its
`user`/`group` win when php-fpm merges the `[www]` sections; see that file's
header for why. Grants are explicit per file where a
directory also holds unrelated content (the `.claude/` folders under `DB/` and
`logs/` are NOT shared). Migration, in order (each step keeps the site up):

```bash
cd /home/pat/kayak
# 1. account (no login, no home)
sudo useradd --system --user-group --no-create-home --home-dir /nonexistent \
     --shell /usr/sbin/nologin kayak-web

# 2. grant kayak-web what PHP needs — ADD before removing www-data's grants
sudo setfacl -m u:kayak-web:x /home/pat                       # traverse only
sudo setfacl -m u:kayak-web:rwx /home/pat/DB                  # WAL sidecars are created here
sudo setfacl -d -m u:kayak-web:rw /home/pat/DB                # ...and must be kayak-web-writable
sudo setfacl -m u:kayak-web:rw /home/pat/DB/kayak.db
sudo setfacl -R -m u:kayak-web:rX /home/pat/var               # status.html (+ default for new files)
sudo setfacl -d -m u:kayak-web:rX /home/pat/var
sudo setfacl -m u:kayak-web:rwx /home/pat/logs                # csp.log
sudo setfacl -m u:kayak-web:rw /home/pat/logs/csp.log
sudo setfacl -R -m u:kayak-web:rX /var/cache/kayak/docroot    # data files PHP reads
sudo setfacl -R -d -m u:kayak-web:rX /var/cache/kayak/docroot
sudo setfacl -m u:kayak-web:r /etc/kayak/runtime-config.json  # until the next emit-config
                                                              # re-installs it root:kayak-web
# Split mode (separation C) replaces the /home/pat/DB grants with a read-only
# snapshot dir and /home/pat/DB-web; see docs/operations.md § "Splitting the
# editor tables out".

# 3. switch the pool user
sudo install -m 0644 -o root -g root deploy/kayak-fpm-pool-user.conf \
     /etc/php/8.4/fpm/pool.d/zz-kayak-user.conf
sudo php-fpm8.4 -t && sudo systemctl restart php8.4-fpm
ps -o user=,group=,cmd= -C php-fpm8.4                         # workers: kayak-web kayak-web

# 4. logrotate now creates csp.log as kayak-web
sudo install -m 0644 -o root -g root deploy/logrotate-kayak-csp /etc/logrotate.d/kayak-csp
sudo chown kayak-web:adm /home/pat/logs/csp.log

# 5. after verifying the site (pages, login, a CSP report, /_internal/):
#    drop www-data's PHP-era grants. Keep its docroot ACL (nginx serves it).
sudo setfacl -x u:www-data /home/pat
sudo setfacl -x u:www-data /home/pat/DB /home/pat/DB/kayak.db
sudo setfacl -d -x u:www-data /home/pat/DB
sudo setfacl -R -x u:www-data /home/pat/var; sudo setfacl -d -x u:www-data /home/pat/var
sudo setfacl -x u:www-data /home/pat/logs;   sudo setfacl -d -x u:www-data /home/pat/logs
```

Rollback (any time before step 5, or after it by re-adding the grants):
`sudo rm /etc/php/8.4/fpm/pool.d/zz-kayak-user.conf && sudo systemctl restart php8.4-fpm`.

New grants for a fresh host follow the same split: `www-data` only gets the
docroot ACL above; everything else listed for `www-data` in this section goes
to `kayak-web` instead. `levels build` adds `u:kayak-web:rX` to the docroot
ACL automatically when the account exists.

**PHP executes from the release, not the docroot (hardening review
2026-11-27).** The docroot is writable by the app user, and so by the hourly
pipeline, which parses outside data feeds. PHP used to run from the copies
there, so anything running as `pat` could change what the website executes.
nginx now runs PHP from `/opt/kayak/current/php` (root-owned, immutable;
`kayak-deploy.sh` stages it from the release's own wheel, and also fills it in
for older releases before activating or rolling back to them). All PHP
locations include `conf/snippets/kayak-php.conf`, which sets that root and
passes the docroot as `DOCUMENT_ROOT`, the only place PHP reads data from. A
`.php` that exists only in the docroot returns 404 and never runs. `levels
build` still copies the PHP tree into the docroot (that is what `php -S` dev
and test servers serve); production ignores those copies.

The current release predates this, so give it a `php/` once. It is the same
code the docroot holds today (byte-identical as of 2026-11-27), so the switch
does not change behavior:

```bash
cd /home/pat/kayak
# 0. preflight: PHP must find the DB via config, not a path relative to its code
sudo grep -c '"database_path"' /etc/kayak/runtime-config.json      # expect 1

# 1. php/ for the live release (new releases get it from kayak-deploy.sh)
REL="$(readlink -f /opt/kayak/current)"
SRC="$(ls -d "$REL"/venv/lib/python3*/site-packages/kayak/web/php)"
sudo cp -R "$SRC" "$REL/php" && ls "$REL/php/login.php"

# 2. let PHP read the release tree (open_basedir += /opt/kayak/releases)
sudo install -m 0644 -o root -g root deploy/kayak-fpm-pool.conf /etc/php/8.4/fpm/pool.d/kayak.conf
sudo php-fpm8.4 -t && sudo systemctl restart php8.4-fpm

# 3. nginx: shared PHP snippet + the locations that include it
sudo install -m 0644 -o root -g root conf/snippets/kayak-php.conf    /etc/nginx/snippets/kayak-php.conf
sudo install -m 0644 -o root -g root conf/snippets/levels-common.conf /etc/nginx/snippets/levels-common.conf
sudo install -m 0644 -o root -g root conf/sites/levels-wkcc-org       /etc/nginx/sites-available/levels-wkcc-org
sudo nginx -t && sudo systemctl reload nginx
```

Verify: the home page, a description page, `/status.json`, `/login.php` and
`/_internal/` all behave as before. A probe file dropped into the docroot is NOT
executed: `echo '<?php echo 1;' > /var/cache/kayak/docroot/zz-probe.php`, then
`curl -s -o /dev/null -w '%{http_code}\n' https://levels.wkcc.org/zz-probe.php`
should print 404; then delete the probe.

Rollback: reinstall the three nginx files from the commit before this change
(`git show <sha>^:conf/snippets/levels-common.conf`, etc.) and reload nginx.
The extra `open_basedir` entry and the `php/` directory are harmless to leave.

## 5. SSL certificates

Temporarily allow HTTP for the ACME challenge:

```bash
sudo mkdir -p /var/www/certbot
```

Create a minimal nginx config for the initial certificate request:

```bash
sudo tee /etc/nginx/sites-available/kayak-acme.conf <<'EOF'
server {
    listen 80;
    server_name levels.mousebrains.com levels.wkcc.org;
    location /.well-known/acme-challenge/ {
        root /var/www/certbot;
    }
    location / {
        return 444;
    }
}
EOF
sudo ln -s /etc/nginx/sites-available/kayak-acme.conf /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t && sudo systemctl reload nginx
```

Request the certificate:

```bash
sudo certbot certonly --webroot -w /var/www/certbot \
    -d levels.mousebrains.com -d levels.wkcc.org
```

Certbot auto-installs a systemd timer for renewal. Verify:

```bash
systemctl list-timers certbot.timer
```

## 6. Nginx configuration

The live config is the three-vhost split under `conf/sites/` plus the shared
`conf/snippets/levels-common.conf` (PHP location, rate-limit bindings, logging,
`security.txt`). `scripts/check-config-drift.sh` holds the authoritative
repo→`/etc/` manifest; `deploy.sh` deliberately never touches `/etc/nginx/`, so
nginx config is installed and updated by hand.

```bash
cd /home/pat/kayak

# Snippets — included by the vhosts, so install these first
sudo cp conf/security-headers.conf           /etc/nginx/snippets/
sudo cp conf/security-headers-turnstile.conf /etc/nginx/snippets/
sudo cp conf/snippets/levels-common.conf     /etc/nginx/snippets/

# http-scope conf.d (rate-limit zones, log format, editor $site_url, GeoJSON
# MIME type) — the first three must load before the vhosts that reference them
sudo cp deploy/ratelimit.conf        /etc/nginx/conf.d/ratelimit.conf
sudo cp deploy/kayak-log-format.conf /etc/nginx/conf.d/kayak-log-format.conf
sudo cp deploy/nginx-editor-env.conf /etc/nginx/conf.d/editor-env.conf
sudo cp conf/mime-extras.conf        /etc/nginx/conf.d/mime-extras.conf  # application/geo+json for .geojson map overlays
sudo cp deploy/nginx-default-server  /etc/nginx/sites-available/default  # stock sites-enabled/default symlink picks this up

# Server blocks
sudo cp conf/sites/levels-mousebrains-com /etc/nginx/sites-available/
sudo cp conf/sites/levels-wkcc-org        /etc/nginx/sites-available/
sudo cp conf/sites/levels-test-wkcc-org   /etc/nginx/sites-available/   # soak host only

# Enable the production vhosts (on the soak/test box, enable levels-test-wkcc-org instead)
sudo ln -sf /etc/nginx/sites-available/levels-mousebrains-com /etc/nginx/sites-enabled/
sudo ln -sf /etc/nginx/sites-available/levels-wkcc-org        /etc/nginx/sites-enabled/
sudo rm -f /etc/nginx/sites-enabled/levels  # drop the retired monolith if present

sudo nginx -t && sudo systemctl reload nginx
```

To update a config file later, `sudo cp` the changed repo file to its `/etc/`
path (run `scripts/check-config-drift.sh` to see exactly what differs), then
`sudo nginx -t && sudo systemctl reload nginx`.

The config assumes:
- Document root: `/home/pat/public_html` — a **real directory** written by `levels build` (`OUTPUT_DIR`), outside the repo
- Database: `/home/pat/DB/kayak.db` (PHP resolves the path from `/etc/kayak/runtime-config.json`, not nginx — see §7)
- Per-vhost certs under `/etc/letsencrypt/live/<hostname>/`

## 7. PHP-FPM configuration

PHP resolves the database path via the typed config
(`/etc/kayak/runtime-config.json`, written by `levels emit-config` — see the
typed-config subsection below), falling back to a `SQLITE_PATH` env var and
then a path relative to the script. On a standard install the JSON provides
it, so no pool edit is needed. To force a path via the pool instead, add to
`/etc/php/*/fpm/pool.d/www.conf`:

```ini
env[SQLITE_PATH] = /home/pat/DB/kayak.db
```

### Config files (`/etc/kayak/env` + `/etc/kayak/secrets.env`)

Two deploy-time files land under `/etc/kayak/`:

- `env` (mode 0644 root:root, world-readable) — `KAYAK_HOME=/home/pat`
  path indirection plus the public `SITE_URL=https://levels.wkcc.org`.
  These are consumed by `kayak-*.service` `ExecStart=` lines, the helper shell
  scripts, and deploy-time Python commands. NOT secrets.
- `secrets.env` (mode 0600 root:www-data) — the Cloudflare Turnstile
  site-verify secret, kept out of world-readable nginx config and
  exposed only to PHP-FPM workers.

All of the work below is packaged in `deploy/install-config.sh`:

```bash
# First run — installs /etc/kayak/env (if missing) + /etc/kayak/secrets.env
# from the templates and exits so you can fill in the Turnstile secret.
# install-config.sh refuses to proceed until TURNSTILE_SECRET is set.
sudo deploy/install-config.sh

# Fill in the real Turnstile secret (dash.cloudflare.com → Turnstile → site → Settings).
sudo -e /etc/kayak/secrets.env

# Second run — installs the PHP-FPM pool overlay + systemd drop-in,
# validates nginx, restarts php-fpm, reloads nginx.
sudo deploy/install-config.sh
```

`KAYAK_HOME` is parameterized via `Environment=KAYAK_HOME=/home/pat`
inside each `kayak-*.service` (the in-unit floor) plus
`EnvironmentFile=-/etc/kayak/env` (which overrides when present).
`ExecStart=` and `ExecStartPost=` then interpolate `${KAYAK_HOME}/…`.
Paths in `WorkingDirectory=` / `EnvironmentFile=` / `ReadWritePaths=`
remain literal — systemd doesn't expand env vars in those directives.

PHP reads `TURNSTILE_SECRET` from the JSON snapshot
`/etc/kayak/runtime-config.json` **only** (T3.3 Phase 4 removed the
getenv fallback); the JSON gets the value via the install wrapper's
secrets.env merge (§ Typed config below). The FPM-pool's
`env[TURNSTILE_SECRET] = $TURNSTILE_SECRET` re-export still puts a copy
in `getenv()`, but no current code reads it — a harmless legacy channel,
kept until the next FPM-config touch.

`/edit.php` used to read `EDIT_PASSWORD` via HTTP Basic Auth; it now gates
maintainer access on the `ed_sess` editor-session cookie (same pattern as
/review.php). The `EDIT_USER` / `EDIT_PASSWORD` env vars and the
`edit-password.conf` snippet are no longer used.

If you're migrating an existing deployment that previously had
`HCAPTCHA_SECRET` (or any captcha secret) in nginx, **rotate the value**
before installing `/etc/kayak/secrets.env` — treat the old one as disclosed.

Captcha provider history: this site originally used hCaptcha (the secret
key was `HCAPTCHA_SECRET`). It switched to Cloudflare Turnstile on
2026-05-01 — Turnstile is invisible by default (no puzzle), single CSP
origin, and free with no usage caps.

### Typed config (`/etc/kayak/runtime-config.json`)

`scripts/deploy.sh` refreshes `/etc/kayak/runtime-config.json` (the JSON
snapshot PHP reads instead of each component re-doing `getenv()`) between
`levels migrate` and `levels build`. To keep that off the pat→root path
(review-3 R1.5), `emit-config` renders the JSON **unprivileged** (as pat) and
pipes it to a **root-owned** install wrapper:

```bash
levels emit-config --dry-run | sudo -n /usr/local/sbin/kayak-install-runtime-config
```

The sudoers grant (`deploy/sudoers.d/kayak-emit-config`) runs **only** that
fixed wrapper — never the pat-writable `/home/pat/.venv/bin/levels`, so a
compromised pat can't substitute code to run as root. The wrapper validates the
piped JSON, **merges `/etc/kayak/secrets.env` into it** (the pat-side render
can't read that root-only file, so `TURNSTILE_*` would otherwise be missing
and captcha silently off — fired in prod, gpt-5.5 take-2 2026-06-03), and
atomically installs it (0640 root:www-data).

Install once on a fresh host (the wrapper first, then the grant):

```bash
sudo install -m 0755 -o root -g root \
    /home/pat/kayak/deploy/kayak-install-runtime-config.sh \
    /usr/local/sbin/kayak-install-runtime-config
sudo install -m 440 -o root -g root \
    /home/pat/kayak/deploy/sudoers.d/kayak-emit-config \
    /etc/sudoers.d/kayak-emit-config
sudo visudo -cf /etc/sudoers.d/kayak-emit-config   # validate
```

Verify:

```bash
/home/pat/.venv/bin/levels emit-config --dry-run | head -5   # renders as pat, no sudo
levels emit-config --dry-run | sudo -n /usr/local/sbin/kayak-install-runtime-config
ls -l /etc/kayak/runtime-config.json                         # → -rw-r----- root www-data
```

Inspect the resolved config any time (human-readable table):

```bash
/home/pat/.venv/bin/levels show-config
```

The JSON file is mode 0640 root:www-data — read it with
`sudo cat /etc/kayak/runtime-config.json` or via `levels show-config
--format json`. No `php-fpm reload` is needed for JSON content
changes; PHP re-reads the file once per request.

## 8. Systemd timers

```bash
# The backup units write to /home/pat/backups (out of the repo, review-4 R5.6);
# create it pat-owned before install — ReadWritePaths= needs it at unit start.
sudo -u pat mkdir -p /home/pat/backups
sudo /home/pat/kayak/systemd/install.service.sh
```

This copies the service/timer units to `/etc/systemd/system/`, enables and starts the timers. The `kayak-backup-offsite.service` is chained from `kayak-backup-weekly.service` via `OnSuccess=` and does not need its own timer.

> **Upgrade note — SA-teardown-B (snapshot retirement).** `install.service.sh`
> only *adds/refreshes* the units in its arrays; it never prunes a unit that was
> removed from the repo. The retired `kayak-metadata-snapshot.{service,timer}` is
> therefore left installed under `/etc/systemd/system` after the pull, and its
> next scheduled fire (~04:30) would fail (`203/EXEC` — the script is deleted) and
> trip the failure-notify chain nightly. So on the deploy that carries
> SA-teardown-B — **before that next fire** — disable and remove it by hand:
>
> ```bash
> sudo systemctl disable --now kayak-metadata-snapshot.timer
> sudo rm /etc/systemd/system/kayak-metadata-snapshot.service \
>         /etc/systemd/system/kayak-metadata-snapshot.timer
> sudo systemctl daemon-reload
> ```
>
> Then drop the now-inert `HC_METADATA_SNAPSHOT=` line from
> `~/.config/kayak/.env` (and `/etc/kayak/env` if present). The R9 cleanup removed
> its one-release allowlist entry, so a stale line now **fails** `deploy.sh`'s
> `validate-config --known-env --strict` gate — remove it before the next deploy.
> Separately, **pause or remove
> the metadata-snapshot check on healthchecks.io** — the retired service pinged
> `${HC_METADATA_SNAPSHOT}` on success, so its check otherwise stops receiving
> pings and fires a false "down" alert once its grace period lapses (operator-only;
> it lives in the healthchecks.io account, not on the host). Re-running
> `install.service.sh` above also refreshes the comment-only-changed
> `kayak-status.{service,timer}`, so the weekly `kayak-config-drift` check stays
> green. Finally, enable `kayak_data` `main` branch protection (require PR + the
> `validate` check + `enforce_admins`) once the snapshot timer is confirmed
> stopped — the last SA-teardown-C step.

Verify:

```bash
systemctl list-timers 'kayak-*' --all
```

Expected schedule (14 timers; most jittered via `RandomizedDelaySec=`):
- **kayak-pipeline.timer** — every hour at `:12` (fetches data, builds HTML)
- **kayak-backup-hourly.timer** — every hour at `:38` (sqlite `.backup` + WAL checkpoint; 12-copy retention; RPO ≤ 1h)
- **kayak-healthcheck.timer** — every hour at `:45` (data-freshness check)
- **kayak-decimate.timer** — daily at 02:32 (thins old observations, VACUUM)
- **kayak-editor-retention.timer** — daily at 03:45 (prunes expired editor sessions + magic links)
- **kayak-status.timer** — daily at 03:30 (renders the `/_internal/status` operator dashboard to `/home/pat/var/status.html`)
- **kayak-fetch-osmb.timer** — daily at 03:30 (fetches configured map overlay GeoJSON; legacy service name)
- **kayak-cert-expiry.timer** — daily at 06:30 (Let's Encrypt cert health probe; pages on <21 days remaining)
- **kayak-cert-renewal-test.timer** — weekly Monday at 04:15 (`certbot renew --dry-run`)
- **kayak-recap.timer** — weekly Monday at 07:00 (pipeline-activity recap email; reads structured events from journald)
- **kayak-backup-weekly.timer** — weekly Sunday at 03:15 (SQLite snapshot + 4-copy retention; off-site upload chains via `OnSuccess=`)
- **kayak-audit-gauges.timer** — weekly Sunday at 03:29 (orphan-gauge + reach-mapping audit, emails maintainer digest)
- **kayak-config-drift.timer** — weekly Sunday at 05:30 (diff repo `conf/`/`deploy/`/`systemd/` against `/etc/`, alert on drift)
- **kayak-heartbeat.timer** — weekly Sunday at 06:00 (mail-path liveness)

## 9. Verify

```bash
# SSL working?
curl -I https://levels.mousebrains.com/

# Static pages served?
curl -s https://levels.mousebrains.com/Oregon.html | head -5

# PHP working?
curl -s "https://levels.mousebrains.com/api.php?id=1&type=flow&days=1" | head

# Gzip active?
curl -sI -H "Accept-Encoding: gzip" https://levels.mousebrains.com/Oregon.html | grep content-encoding
# Should show: content-encoding: gzip

# Pipeline running?
journalctl -u kayak-pipeline.service --since "1 hour ago" --no-pager
```

## 10. HSTS

HSTS is set in the `security-headers.conf` / `security-headers-turnstile.conf` snippets (`add_header Strict-Transport-Security "max-age=63072000; includeSubDomains" always;`), which every vhost includes — there is no separate per-server directive. After installing the snippets (§6), verify:

```bash
sudo nginx -t && sudo systemctl reload nginx
curl -sI https://levels.wkcc.org/ | grep -i strict-transport
# Expect: strict-transport-security: max-age=63072000; includeSubDomains
```

`preload` is intentionally OFF — submitting to hstspreload.org is a one-way commitment; revisit only after the operator has run with `preload` locally for a few months and is confident in maintaining HSTS forever.

## 11. Fail2ban

`deploy/fail2ban/` mirrors the live `/etc/fail2ban/` layout. The defaults
ban after 5 failed logins in 10 minutes, escalate ban duration on repeat
offenders (up to a week), and run extra jails targeting credential-harvest
scanners and bare-IP probes against the default server block.

```bash
sudo apt-get install -y fail2ban
sudo cp deploy/fail2ban/jail.local                              /etc/fail2ban/jail.local
sudo cp deploy/fail2ban/jail.d/kayak-edit.conf                  /etc/fail2ban/jail.d/
sudo cp deploy/fail2ban/jail.d/kayak-editor-auth.conf           /etc/fail2ban/jail.d/
sudo cp deploy/fail2ban/filter.d/nginx-edit-auth.conf           /etc/fail2ban/filter.d/
sudo cp deploy/fail2ban/filter.d/nginx-editor-auth.conf         /etc/fail2ban/filter.d/
sudo cp deploy/fail2ban/filter.d/nginx-malicious.conf           /etc/fail2ban/filter.d/
sudo cp deploy/fail2ban/filter.d/nginx-default-block.conf       /etc/fail2ban/filter.d/
sudo systemctl enable --now fail2ban
sudo fail2ban-client status   # should list every jail above as active
```

Jails:

| Jail | Triggers on | Source log |
|---|---|---|
| `sshd` | failed SSH logins | journald |
| `nginx-http-auth` | nginx 401s (basic-auth) | `kayak-error.log` |
| `nginx-botsearch` | known bot paths | `kayak-access.log` |
| `nginx-limit-req` | rate-limit zone violations | `kayak-error.log` |
| `nginx-malicious` | `.env`, `.git`, `wp-config.php`, etc. | `access.log` + `kayak-access.log` |
| `nginx-default-block` | any hit on the bare-IP default vhost | `blocked-access.log` |
| `nginx-edit-auth` | 401 on `/edit.php` | `kayak-access.log` |
| `nginx-editor-auth` | 4xx / 429 on `/login.php` + `/auth.php`, plus POST `/login.php` (each submit costs one magic-link email) | `kayak-access.log` |

Inspect a jail's bans: `sudo fail2ban-client status nginx-editor-auth`.
Unban an IP: `sudo fail2ban-client set <jail> unbanip <addr>`.

## 12. SSH hardening

`deploy/sshd_config.d/hardening.conf` is the live `/etc/ssh/sshd_config.d/hardening.conf`:
key-only auth, AllowUsers pat, ed25519-only host + client keys, AEAD ciphers,
modern + post-quantum kex, IPv4-only (so fail2ban's IPv4 jails see everything).
`MaxStartups 5:50:30` allows up to five concurrent unauthenticated handshakes
before nginx-style 50% drop kicks in (hard cap at 30) — loose enough to allow
multi-session work and forwarded channels, tight enough to resist scanner
floods (with fail2ban already on `sshd`).

```bash
sudo cp deploy/sshd_config.d/hardening.conf /etc/ssh/sshd_config.d/hardening.conf
sudo sshd -t && sudo systemctl reload ssh
```

## 13. nftables firewall

`deploy/nftables.conf` is the live `/etc/nftables.conf`: drop-by-default
input policy, accept established/related, allow ICMP, rate-limit new SSH
to 3/min/IP (3:50:10 burst), accept HTTP/HTTPS, log+drop everything else.
Forward chain dropped (the box isn't a router). The fail2ban-managed
`f2b-table` adds dynamic ban sets that reject early in the input path.

```bash
sudo cp deploy/nftables.conf /etc/nftables.conf
sudo systemctl enable --now nftables
sudo nft list ruleset | head -40   # smoke check
```

## 14. sysctl kernel hardening

`deploy/sysctl.d/` carries four drop-ins for `/etc/sysctl.d/`:

| File | Purpose |
|---|---|
| `90-hardening.conf` | Reverse path filter, no ICMP redirects, syncookies on, martian logging |
| `90-swap.conf` | `vm.swappiness=10` (paired with the swap file in §15) |
| `92-local-hardening.conf` | `kernel.unprivileged_userns_clone=0`, eBPF disabled, kexec_load disabled |
| `99-hardening.conf` | `kernel.kptr_restrict=1` (block /proc kernel pointer leaks) |

```bash
sudo cp deploy/sysctl.d/*.conf /etc/sysctl.d/
sudo sysctl --system   # reload all and print effective values
```

## 15. Swap file

Hetzner CPX11 ships with 1.9 GB RAM and no swap. The pipeline peaks at
~600 MB and `levels decimate` VACUUM can hit ~1 GB; the right
absorption is a 4 GB swap file + `vm.swappiness=10` so the kernel
prefers evicting file cache over anonymous pages.

```bash
sudo fallocate -l 4G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
# swappiness is set by deploy/sysctl.d/90-swap.conf in §14
free -h    # confirm: Swap 4.0Gi
```

## 16. Unattended security upgrades

Debian's `unattended-upgrades` package handles security updates. The
local override at `deploy/apt.conf.d/50unattended-upgrades-local` adds
auto-reboot at 04:00 if an update needs one (which is *after* the 03:15
weekly backup starts, leaving the backup ~45 min to finish before any
reboot; pick a different time if either ever shifts).

```bash
sudo apt-get install -y unattended-upgrades apt-listchanges
sudo cp deploy/apt.conf.d/50unattended-upgrades-local \
    /etc/apt/apt.conf.d/50unattended-upgrades-local
sudo unattended-upgrade --dry-run -v | tail -10   # smoke check
```

## 17. Outgoing mail (msmtp + Gmail relay)

The box has no local MTA. Outbound alerts (heartbeat, audit digests,
contact form, magic-link emails) flow through msmtp to Gmail's SMTP.

1. Create a Google account app password at <https://myaccount.google.com/apppasswords>.
2. Install msmtp and aliases:

   ```bash
   sudo apt-get install -y msmtp msmtp-mta
   sudo cp deploy/msmtprc.example /etc/msmtprc
   sudo sed -i 's/APP_PASSWORD_HERE/your-16-char-app-password/' /etc/msmtprc
   sudo chown root:msmtp /etc/msmtprc
   sudo chmod 640 /etc/msmtprc
   sudo cp deploy/msmtp-aliases /etc/msmtp-aliases
   ```

3. Smoke-test:

   ```bash
   echo "test" | msmtp --debug pat.kayak@gmail.com 2>&1 | tail -20
   ```

## 18. Cloud backup (future — Hetzner Storage Box)

The local backup retains 4 weekly copies on the VPS. For off-site redundancy,
add a Hetzner Storage Box (BX11: 1 TB, ~3.80 EUR/month). Transfers stay
within the Hetzner network — no egress fees.

### Storage Box setup

1. Order a Storage Box from the Hetzner console. Note the credentials
   (e.g. `u123456`, hostname `u123456.your-storagebox.de`).

2. Enable SSH support in the Storage Box settings panel (disabled by default).

3. Set up SSH key auth from the VPS (the backup runs as user `pat`):

   ```bash
   # Generate a key if pat doesn't have one
   sudo -u pat ssh-keygen -t ed25519 -C "kayak-backup" -f /home/pat/.ssh/id_storagebox

   # Install the key on the Storage Box (port 23 for SSH)
   ssh-copy-id -p 23 -i /home/pat/.ssh/id_storagebox.pub u123456@u123456.your-storagebox.de

   # Create the backup directory
   ssh -p 23 -i /home/pat/.ssh/id_storagebox u123456@u123456.your-storagebox.de mkdir -p backups
   ```

4. Add the rsync step to `systemd/kayak-backup-weekly.sh`, after the local
   backup and before the retention cleanup:

   ```bash
   # Off-site copy to Hetzner Storage Box
   STORAGEBOX="u123456@u123456.your-storagebox.de"
   SSH_KEY="/home/pat/.ssh/id_storagebox"
   rsync -az -e "ssh -p 23 -i $SSH_KEY" "$DEST" "$STORAGEBOX:backups/"
   ```

5. Test manually:

   ```bash
   sudo -u pat /home/pat/kayak/systemd/kayak-backup-weekly.sh
   ssh -p 23 -i /home/pat/.ssh/id_storagebox u123456@u123456.your-storagebox.de ls -lh backups/
   ```

### Storage Box retention

The rsync copies each weekly backup to the Storage Box but does not
delete old remote copies. This is intentional — disk is cheap and the
DB is small. To apply the same 4-copy retention remotely, add after
the rsync:

```bash
# Clean remote backups: keep positions 0, 1, 3, 5 (same as local)
ssh -p 23 -i "$SSH_KEY" "$STORAGEBOX" bash -s <<'REMOTE'
cd backups
mapfile -t backups < <(ls -1r kayak-*.db 2>/dev/null)
keep=(0 1 3 5)
for i in "${!backups[@]}"; do
    skip=false
    for k in "${keep[@]}"; do [[ "$i" -eq "$k" ]] && skip=true && break; done
    [[ "$skip" == false ]] && rm -f "${backups[$i]}"
done
REMOTE
```

## Local Development Setup

For development on a non-production machine (e.g., Hetzner dev VPS). Uses separated
paths to keep the venv, database, and document root outside the git repo.

### Paths

| Component | Path |
|---|---|
| Git repo | `/home/pat/kayak` |
| Virtual environment | `/home/pat/.venv` |
| Configuration | `~/.config/kayak/.env` |
| SQLite database | `/home/pat/DB/kayak.db` |
| Document root | `/home/pat/public_html` (real dir, `OUTPUT_DIR` — outside the repo) |

### Setup steps

```bash
# 1. System packages (Debian 13)
sudo apt install -y nginx php8.4-fpm php8.4-sqlite3 python3 python3-venv sqlite3 acl

# 2. Virtual environment
python3 -m venv /home/pat/.venv
/home/pat/.venv/bin/pip install -e "/home/pat/kayak[dev]"

# 2b. Metadata repo (the CSVs + reaches*.json — separate from the code repo).
#     The load in step 6 (sync-metadata + import_metadata) reads it via DATASET_DIR.
sudo -u pat git clone git@github.com:mousebrains/kayak_data.git /home/pat/kayak_data

# 3. Directories (docroot is a real dir outside the repo — no symlink)
mkdir -p /home/pat/.config/kayak /home/pat/DB /home/pat/public_html

# 4. Environment file (~/.config/kayak/.env)
cat > /home/pat/.config/kayak/.env <<'EOF'
SQLITE_PATH=/home/pat/DB/kayak.db
DATABASE_URL=sqlite:////home/pat/DB/kayak.db
DATASET_DIR=/home/pat/kayak_data
SITE_URL=https://levels.wkcc.org
OUTPUT_DIR=/home/pat/public_html
EDITOR_FEATURE=1
EOF

# 5. ACLs for nginx (www-data) — docroot is a real dir; www-data gets ZERO repo access (R2.6)
mkdir -p /home/pat/var                                    # status-cache dir, OUTSIDE the repo (status.html)
setfacl -m u:www-data:x /home/pat                         # traverse only — NOT into /home/pat/kayak
setfacl -R -m u:www-data:rX /home/pat/public_html         # read the built site
setfacl -R -d -m u:www-data:rX /home/pat/public_html      # default for new files
setfacl -R -m u:www-data:rX /home/pat/var                 # operator status cache (out of repo)
setfacl -R -d -m u:www-data:rX /home/pat/var              # default for new files
setfacl -R -m u:www-data:rwX /home/pat/DB                 # DB read/write (WAL needs write)
setfacl -R -d -m u:www-data:rwX /home/pat/DB              # default for new DB files

# 6. Initialize and run (same sequence as § 4 — plain init-db leaves every
#    source an orphan and renders an empty site)
/home/pat/.venv/bin/levels init-db                                 # schema + stamped migrations
/home/pat/.venv/bin/levels sync-metadata                          # gauges/reaches/sources/links (CSVs, by id)
/home/pat/.venv/bin/python /home/pat/kayak/scripts/import_metadata.py  # reach geom/gradient JSON sidecars
/home/pat/.venv/bin/levels pipeline                               # fetch live data, generate HTML
```

### config.py .env resolution

`kayak.config` checks `~/.config/kayak/.env` first, then falls back to the
default `load_dotenv()` search (current directory upward). PHP gets the DB
path from `/etc/kayak/runtime-config.json` (written by `levels emit-config`),
not from the `.env` file.

## Troubleshooting

**PHP returns 502 Bad Gateway:**
Check the socket path matches your PHP version:
```bash
ls /run/php/php*-fpm.sock
```
Update `fastcgi_pass` in `conf/snippets/levels-common.conf` to match.

**Pipeline fails with permission errors:**
The systemd services run as user `pat`. Ensure the kayak directory and database are owned by that user:
```bash
sudo chown -R pat:pat /home/pat/kayak
```

**Certbot renewal fails:**
Ensure the ACME challenge location is still in the nginx config and `/var/www/certbot` exists:
```bash
sudo certbot renew --dry-run
```

**Undeclared-station drops / non-zero `fetch` in pipeline logs:**
Since S1, `levels fetch` no longer auto-creates `source` rows. A station a feed emits that has no `source` row is **dropped** (its known sibling stations are still saved), and under the default `reject` policy the `fetch` step exits non-zero so the failure alerts — while the rest of the pipeline (build, etc.) still runs. Fix it by declaring the station in the dataset (`source.csv` + a `gauge_source` link, authored via `sources.yaml`), or, for a broad feed you knowingly don't fully track, set that URL's `unknown_station_policy: ignore`. The ERROR log line names the URL and the dropped station(s).
