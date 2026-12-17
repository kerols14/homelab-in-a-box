# Homelab in a Box

![Homelab in a Box: a small-office IT setup in 12 containers, started with one command](docs/hero.jpg)

**A small-office IT setup for a dental practice, in 12 Docker containers that start with one command.**
One directory account signs people in to the file server and to monitoring, their groups decide what
they can open, alerts email the IT team when something breaks, and every nightly backup is
test-restored before it counts. See [Start it](#start-it): it works the same on Windows, macOS and Linux.

<p align="center"><img src="docs/demo.gif" width="860" alt="Stopping the file server: the card turns red, an alert fires with its fix, and it clears after a restart"></p>
<p align="center"><sub>Breaking it on purpose: stop the file server, watch the alert fire with its fix and an email go out, then watch it recover. Real time is shown in the caption.</sub></p>

What's inside:

- a **directory** (LDAP) with people and groups, like a lightweight Active Directory,
- a **file server** where people sign in with their directory account and get shared folders by group,
- **monitoring** with Prometheus and Grafana, where the same directory accounts sign in and roles come from groups,
- **alerts** that email the IT team when a service goes down, someone starts guessing passwords, or backups stop,
- **nightly backups that prove they work**: every backup is test-restored before it counts, and one command puts files back,
- **an admin tool** for the jobs IT does every week: onboarding, offboarding, password resets and access reviews.

| What it shows | Where to look |
|---|---|
| Identity and access: one directory, group-based permissions, joiners and leavers, access reviews | [The auth bridge](#the-auth-bridge-one-account-for-the-file-server), [`labctl`](#everyday-it-jobs-labctl) |
| Monitoring and alerting that's quiet until it matters, with the fix in every alert | [Monitoring and alerts](#monitoring-and-alerts) |
| Backup and recovery that is tested, not assumed | [Backups that prove they work](#backups-that-prove-they-work) |
| Configuration as code, tested end to end and in CI | [Tested](#tested) |

Everything is configuration as code: the people, groups, shared folders, alert rules, alert tests and
dashboard are text files in this folder, checked by a CI workflow.

Part 1 of a three-project IT portfolio for the fictional **Riverbend Dental Group**, with
[AI Help Desk Agent](https://github.com/kerols14/ai-help-desk-agent) (its IT support) and [SOC Lite Monitor](https://github.com/kerols14/soc-lite-monitor)
(its security monitoring).

![Start page with live status, uptime and response times](docs/screenshots/portal.png)

## Start it

You need **Docker**: Docker Desktop on Windows or Mac, or Docker Engine on Linux. From this folder:

```
docker compose up -d
```

On **Windows**, install Docker Desktop (it runs on WSL 2), start it, and run that command in PowerShell.
The helper scripts in `scripts/` need only **Python 3.11 or newer**, with nothing to install; run them as
`py scripts\seed_files.py` on Windows and `python3 scripts/seed_files.py` on macOS and Linux (the examples
below say `python`). The repository keeps Unix line endings in every config file
([`.gitattributes`](.gitattributes)), so a Windows checkout can't break the containers' configs.

The first start downloads the images and takes a minute or two. Then open the start page at
**http://localhost:8080**. It links to every service and shows whether each one is up.

| Service | Address | Sign in |
|---|---|---|
| Start page | http://localhost:8080 | none |
| Directory admin (LLDAP) | http://localhost:17170 | `admin` / `Directory-Admin-2026` |
| File server (SFTPGo) | http://localhost:8081/web/client | any person below |
| File server over SFTP | `sftp -P 2022 mlopez@localhost` | any person below |
| File server as a network drive (WebDAV) | `http://localhost:8090` | any person below |
| Grafana | http://localhost:3000 | `scarter` (admin) or `radams` (viewer) |
| Alert inbox (Mailpit) | http://localhost:8025 | none |
| Prometheus | http://localhost:9090 | none |
| Backups | http://localhost:9200/backups (list), `POST /run` (take one now) | none |

Every person uses the demo password `Riverbend-Demo-2026`:

| Person | Group | File server | Grafana |
|---|---|---|---|
| `scarter` Sam Carter | it_admins | every share, can change files | Admin |
| `mlopez` Maria Lopez, `jpark` Jenny Park | front_desk | Front Desk, Everyone | no access |
| `lbennett` Laura Bennett, `ohughes` Owen Hughes | clinical | Clinical, Everyone | no access |
| `radams` Rachel Adams | management | Management, Everyone, Front Desk (read only) | Viewer |

To make the shares look lived in, load some everyday office files (made up, no patient data):

```
python scripts/seed_files.py
```

Stop it with `docker compose down`. Your data stays in Docker volumes;
`docker compose down -v` erases it and starts fresh next time.

## How it fits together

```
                         ┌─────────────────────────────┐
  people ──────────────▶ │ Directory (LLDAP)           │ ◀── directory/users/*.json, groups/*.json
                         │ users and groups over LDAP  │     loaded by directory-setup at every start
                         └──────┬───────────────┬──────┘
                    lookup + password check     │ LDAP sign-in, group → role
                                │               │
  browser / SFTP / ┌────────────▼───┐    ┌──────▼──────┐
  network drive ──▶│ File server    │    │ Grafana     │◀── dashboards and data sources
                   │ (SFTPGo)       │    │             │    provisioned from monitoring/grafana
                   │   │ every sign-in   └──────▲──────┘
                   │   ▼            │           │
                   │ Auth bridge ───┼── sign-in metrics ──┐
                   │ (Python)       │                     │
                   └────────────────┘              ┌──────┴──────┐   ┌──────────────┐   ┌─────────────┐
                                                   │ Prometheus  │──▶│ Alertmanager │──▶│ Mailpit     │
  blackbox exporter: is each service answering? ──▶│ + alert     │   │ groups and   │   │ (the IT     │
  node exporter: CPU, memory, disk, network ──────▶│   rules     │   │ routes them  │   │  team inbox)│
                                                   └─────────────┘   └──────────────┘   └─────────────┘
```

### The auth bridge: one account for the file server

SFTPGo can ask an outside program to check each password. [`authbridge/bridge.py`](authbridge/bridge.py)
is that program, under 300 lines of Python:

1. It looks the person up in the directory with a **read-only service account** (`svc_lookup`).
2. It checks the password by **signing in to the directory as that person**. The bridge never stores or sees a password hash.
3. It turns the person's groups into folders and permissions using [`authbridge/shares.toml`](authbridge/shares.toml):

   ```toml
   [[share]]
   name = "Front Desk"
   folder = "front-desk"
   write = ["front_desk"]
   read = ["management"]
   ```

4. It counts every sign-in by result (`success`, `bad_password`, `unknown_user`, ...) for Prometheus.

So access is managed in one place. Add someone to `front_desk` in the directory and they see the
Front Desk folder the next time they sign in; remove them and it's gone. Usernames are checked
against a strict pattern before they reach an LDAP query, so filter injection like `*)(uid=*` is
refused.

### Monitoring and alerts

Prometheus collects numbers every 15 seconds. The blackbox exporter checks each service the way a
person would (open the web page, connect to the LDAP or SFTP port). The rules in
[`monitoring/prometheus/alerts.yml`](monitoring/prometheus/alerts.yml):

| Alert | Fires when | Severity |
|---|---|---|
| ServiceDown | a service hasn't answered for 1 minute | critical |
| ServiceSlow | a web service takes over 2 s to answer for 5 minutes | warning |
| FileServerPasswordGuessing | more than 10 failed file server sign-ins in 5 minutes | warning |
| DirectoryUnreachable | the auth bridge can't reach LDAP, so nobody can sign in | critical |
| HostLowDiskSpace | under 10% disk free for 5 minutes | warning |
| HostHighMemory | over 90% memory used for 5 minutes | warning |
| BackupMissing | no verified backup for over 26 hours | critical |
| BackupFailed | a backup run failed or didn't pass its test restore | warning |
| BackupServiceDown | the backup service isn't running | warning |

Each alert says what happened and **what to do about it**, naming the exact container to look at
(`docker compose logs --tail 50 fileserver`), because every health check carries a `container`
label. Alertmanager is set up to keep the noise down:

- **Grouping.** When the file server stops, its web, SFTP and WebDAV checks all fail. That's one
  email ("ServiceDown: fileserver (3 health checks)"), not three.
- **Inhibition.** If the directory itself is down, the "file server can't reach the directory" alert
  is held back, since it adds nothing.
- **A readable email.** A custom template ([`monitoring/alertmanager/templates/email.tmpl`](monitoring/alertmanager/templates/email.tmpl))
  puts the fix in a box at the top, in local time, with links to the start page and Grafana.

| | |
|---|---|
| ![Alert email](docs/screenshots/alert-email.png) | ![Resolved email](docs/screenshots/alert-resolved.png) |
| The outage email: one email for three failing checks, each with its fix | The "resolved" email that follows |

The alert rules have their own **unit tests** ([`monitoring/prometheus/tests/alerts_test.yml`](monitoring/prometheus/tests/alerts_test.yml)),
run with Prometheus's `promtool`. They feed in made-up numbers and check that, for example, a
service down for 30 seconds does *not* page anyone but one down for 90 seconds does, and that three
typos don't count as password guessing but a burst of 30 failures does.

![Grafana dashboard after an outage drill](docs/screenshots/grafana-dashboard.png)

The red blocks in "Up and down over time" are real outage drills: the file server was stopped, the
alert email arrived about 90 seconds later, and the service came back. The backup row shows the
newest verified backup and how many accounts its test restore found.

## Backups that prove they work

A backup you've never restored is a hope, not a backup. The backup service
([`backup/backup.py`](backup/backup.py), standard library only) runs every night and once at start:

1. **Consistent copies.** Databases (the directory's and the file server's) are copied with SQLite's
   online backup API, so a database being written to is still captured cleanly. Every source is
   mounted read only.
2. **One archive** per run, with a manifest of SHA-256 checksums, owners and permissions.
3. **A test restore of every backup.** The archive is read back into a scratch folder, every checksum
   is checked, each database passes `PRAGMA integrity_check`, and the directory database is opened
   and its accounts counted. Only then does the backup count as a success. One that fails is deleted
   and `BackupFailed` fires.
4. **Retention.** The newest 7 are kept (`BACKUP_KEEP`).

Restoring is one command. It stops the service that owns the data, verifies the archive again (so a
damaged backup never overwrites good data), puts the files back with their original owners, and
starts the service:

```
python scripts/restore.py                       # list backups
python scripts/restore.py latest --only files   # someone deleted a shared file
python scripts/restore.py latest                # rebuild the directory and the file server
```

**Restore drill** (`python scripts/smoke_test.py --restore`): save a file, back up, delete the file,
restore, read it back, then check people can still save new files. On my runs the file was readable
again 7 to 9 seconds after the restore started.

That last check exists because it caught a real bug. An early version restored files correctly but
recreated their folders as `root`, so the file server could read everything and save nothing.
Restores now carry owners and permissions for folders too, and the drill checks that saving works.

## Everyday IT jobs: `labctl`

[`scripts/labctl.py`](scripts/labctl.py) does the jobs that come up every week, through the
directory's admin API. It reads the same `shares.toml` and Grafana role mapping the services use, so
what it reports is what people actually get (a unit test checks it against the auth bridge for every
combination of groups).

```
$ python scripts/labctl.py onboard tnguyen --name "Tom Nguyen" --group front_desk
Created Tom Nguyen (tnguyen) in front_desk.
Temporary password: Juniper-Orchid-Yarrow-6397
Give it to them in person or by phone, not by email.
  Front Desk   can change files  in front_desk
  Clinical     no access
  Management   no access
  Everyone     can change files  in front_desk
  Grafana      no access         not in a group Grafana allows
Saved directory/users/tnguyen.json

$ python scripts/labctl.py offboard tnguyen
Offboarding Tom Nguyen (tnguyen). They could open:
  ...
  done  password replaced with a random one nobody knows
  done  removed from front_desk
  done  deleted directory/users/tnguyen.json
Still to do by hand: hand their home folder (fileserver data/home/tnguyen) to their manager, and collect keys and badges.
```

- **onboard** creates the account, adds the groups, sets a temporary password that's easy to read
  out over the phone, and adds the person to `directory/users/` without the password.
- **offboard** cuts access the same minute: the password is replaced first, so even a session in
  progress can't sign in again, then the groups go, then the config file, so a restart can't bring
  them back. `--delete` removes the account; by default it's kept, locked, for the record.
- **review** writes a Markdown access review (who can open each folder and why) and flags anything
  odd: more than two IT admins, people in no groups, accounts created by hand that a rebuild would lose.
- **access mlopez** explains one person's access, and **reset-password** gives them a new temporary one.

The smoke test onboards a throwaway account, signs in with its temporary password, offboards it,
and checks the same password is refused.

## Try it: break something

```
docker compose stop fileserver
```

Within 15 seconds the start page shows the file server as **DOWN**. After a minute Prometheus fires
*ServiceDown*, and the email shows up at http://localhost:8025. Then:

```
docker compose start fileserver
```

and a **RESOLVED** email follows.

To see the security alert, fail to sign in a dozen times:

```
for i in $(seq 12); do curl -s -o /dev/null -u jpark:wrong$i -X PROPFIND http://localhost:8090/; done
```

The file server also blocks an address on its own after repeated failures (SFTPGo's defender),
so password guessing is both stopped and reported.

## Tested

**End to end** ([`scripts/smoke_test.py`](scripts/smoke_test.py), standard library only):

```
python scripts/smoke_test.py            # 27 checks, about 15 seconds
python scripts/smoke_test.py --restore  # + the restore drill (5 more checks)
python scripts/smoke_test.py --outage   # + stops the file server and waits for the alert email
```

It checks that every service is up, the directory has the right people in the right groups, each
person can (and can't) read and write the right shared folders over WebDAV, wrong passwords and
unknown accounts are refused, a new starter can sign in and a leaver can't, a backup passes its test
restore, Grafana gives scarter Admin and radams Viewer and turns mlopez away, and Prometheus counts
the sign-ins. On my last run, from `docker compose down -v` and a fresh start: **all 32 checks
passed with `--restore`**, and the `--outage` drill's email arrived **90 seconds** after the file
server stopped.

**Unit tests** (no Docker needed):

```
pip install pytest ldap3 ruff
python -m pytest -q          # 44 tests
ruff check .                 # lint (settings in pyproject.toml)
```

They cover the auth bridge (group-to-folder mapping, every refusal reason, the HTTP endpoints), the
backup service (a live database is snapshotted consistently, a one-byte change fails verification, an
empty directory fails the restore check, pruning, restoring files and empty folders, refusing a
damaged archive), labctl (it reports exactly what the auth bridge grants, the access review's
findings), and that the config files agree with each other.

**Alert rule tests**: `promtool test rules` on [`alerts_test.yml`](monitoring/prometheus/tests/alerts_test.yml), 4 scenarios.

**CI**: [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs the unit tests and lint, checks the
Compose, Prometheus and Alertmanager configs, runs the alert tests, makes sure the dashboard JSON
matches its generator, then starts the whole lab and runs the smoke test with the restore drill. I ran
every one of those commands locally; the workflow itself hasn't run on GitHub yet, because this
folder isn't a repository yet.

I ran all of this on Linux with Docker Engine 29 and Compose v5. Docker Desktop on Windows and Mac
runs the same images; there the host numbers (CPU, memory, disk) describe Docker Desktop's
virtual machine rather than your PC.

## Before using it for real

This is a lab. For a real office:

- **Change every password.** Copy `.env.example` to `.env` and change the values, and change the
  passwords in `directory/users/*.json` (or set them in the directory admin and remove the files).
  The `svc_lookup` password must match `LOOKUP_SERVICE_PASSWORD`.
- **Turn on encryption.** Inside the Docker network LDAP runs without TLS. Put LDAPS in front of the
  directory and HTTPS in front of the web services (for example with Caddy or Traefik).
- **Send alerts somewhere real.** Point `smtp_smarthost` in `monitoring/alertmanager/alertmanager.yml`
  at a mail server, or add a Microsoft Teams or Slack receiver.
- **Keep a copy of the backups somewhere else.** The `backups` volume is on the same disk as the data.
  Copy it off the machine every night (another disk, a NAS, or cloud storage with versioning) so one
  failed disk or one ransomware infection can't take both. The backups hold the file server's host
  keys and the directory's settings, so treat them as secrets.

## Project layout

```
docker-compose.yml                  all 12 services, their settings and volumes
.env.example                        the passwords to change
directory/users/, directory/groups/ the people and groups, loaded into LLDAP at every start
authbridge/                         the Python auth bridge, its Dockerfile and shares.toml
fileserver/folders.json             the shared folders SFTPGo creates at start
backup/backup.py                    nightly verified backups, and the restore logic
monitoring/prometheus/              what to watch (prometheus.yml), when to alert (alerts.yml) and its tests
monitoring/alertmanager/            where alerts go, grouping, and the email template
monitoring/blackbox/                how services are checked
monitoring/grafana/                 LDAP sign-in, data sources and the dashboard
portal/index.html                   the start page
scripts/labctl.py                   onboarding, offboarding, password resets, access reviews
scripts/restore.py                  restore from a backup
scripts/seed_files.py               sample office files for the demo
scripts/smoke_test.py               end-to-end test, restore drill and outage drill
scripts/build_dashboard.py          generates the Grafana dashboard JSON
tests/                              unit tests for the auth bridge, backups and labctl
.github/workflows/ci.yml            CI: tests, config checks, alert tests, end-to-end run
pyproject.toml                      lint and test settings
.gitattributes                      Unix line endings, so a Windows checkout works
```

## Screenshots

| | |
|---|---|
| ![File server](docs/screenshots/fileserver-front-desk.png) | ![Directory](docs/screenshots/directory-users.png) |
| Maria's view of the Front Desk share in the file server | People in the directory |
| ![Alert inbox](docs/screenshots/alert-inbox.png) | ![Prometheus alerts](docs/screenshots/prometheus-alerts.png) |
| Alert emails from the outage drill and the password guessing | Alert rules in Prometheus |
| ![File server home](docs/screenshots/fileserver-home.png) | ![Start page during an outage](docs/screenshots/portal-outage.png) |
| What Maria sees when she signs in | The start page during an outage, with each alert's fix |
