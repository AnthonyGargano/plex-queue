# Plex Queue

[![CI](https://github.com/AnthonyGargano/plex-queue/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/AnthonyGargano/plex-queue/actions/workflows/ci.yml)

A self-hosted Python automation project that uses Telegram as an operator interface for a Plex media library and a Deluge download host. It checks the library before queueing transfers, coordinates local or remote hosts, and supports controlled library maintenance.

This is a personal homelab project intended for media you are authorized to access and manage, not a production or multi-tenant service.

[Setup](#setup) · [Architecture](#architecture) · [Library maintenance](#library-tidy) · [Observability](#observability-optional) · [Development](#development)

## Architecture

```mermaid
flowchart TD
    User["Telegram owner / allowed guests"] --> Bot["Telegram bot"]
    CLI["Local operator CLI"] --> App["Service and maintenance workflows"]
    Bot --> App
    App --> Library["Plex index and local media files"]
    App --> Host["Download host: local, Hyper-V or SSH"]
    Host --> Deluge["Deluge"]
    App --> State["Local state and action ledgers"]
    App -. "optional OTLP" .-> Collector["OpenTelemetry Collector"]
    Collector --> Kafka["Kafka event topics"]
    Collector --> Metrics["Prometheus metrics"]
    Collector --> Logs["Loki logs"]
    Collector --> Traces["Tempo traces"]
    Metrics --> Grafana["Grafana"]
    Logs --> Grafana
    Traces --> Grafana
```

### Engineering decisions

| Concern | Approach |
|---|---|
| Duplicate work | Check indexed and on-disk media before queuing; use explicit quality and coverage rules ([decide.py](src/plex_queue/decide.py)) |
| Host orchestration | Separate local and remote download-host handling; Hyper-V guests may be started when needed, but remote SSH hosts are not powered on automatically ([host.py](src/plex_queue/host.py)) |
| Access and trust | Owner/guest permissions, request limits, signed state and SSH host-key verification ([access.py](src/plex_queue/access.py), [signed_state.py](src/plex_queue/signed_state.py)) |
| Safe library operations | Audit-first maintenance with explicit confirmation for trash, move and rename actions ([tidy.py](src/plex_queue/tidy.py)) |
| Observability | Structured events and optional OTLP export to a locally deployed Collector; the Collector sends signals to Kafka and the monitoring backends ([observability](observability/README.md)) |

The telemetry stack is optional and lab-oriented, not a hardened internet-facing deployment. The application continues operating when optional telemetry is unavailable. See [homelab security expectations](SECURITY_homelab.md) before deploying.

## Request and queue behavior

The bot reads the Plex library and configured video drives, then talks to Deluge on the application host, a local Hyper-V VM, or another machine over SSH. If a Hyper-V VM is off, the bot starts it and waits until SSH answers. A remote SSH host is never powered on by the bot. The SSH host key is pinned in `data/ssh_known_hosts`; a changed key is refused. `/claim` is limited to a few attempts per hour, and `/deny` clears that person's pending title choice.

Send a title in Telegram. A bare title is looked up on IMDB; you are asked movie or TV show only when the title is both, or the lookup is unsure. When several IMDB titles match, the bot offers up to five numbered picks. An IMDB link, such as `https://www.imdb.com/title/tt0133093/`, names the exact title and skips that question. A season or episode code is treated as a show. Saying `Title movie` when IMDB only lists a TV show is challenged (reply with `tv show`, `S01`, or an IMDB link) instead of searching films blindly.

- If a copy is already 1080p or higher, the bot tells you to check Plex and does not queue anything. A widescreen 1080p file is often stored as 1920x800; that still counts as 1080p.
- "All of the Clerks movies", or a trilogy, looks up each movie. Anything already at 1080p is left alone. A missing movie, or one below 1080p, is queued by itself. The summary says how many were covered, queued, or left unfilled. Sets whose titles do not share a prefix (Dark Knight, Cornetto) use a built-in member list.
- A bare TV show name does not count as owned from one episode. It lists seasons on disk and asks for `S01` or `S01E01`. A season is treated as owned only when episodes 1 through the highest owned episode are all present at 1080p with no gaps.
- If the copy on disk is below 1080p, and a 1080p or 4K release exists, that release is queued.
- If you don't have it, it is queued. A 1080p release is preferred when one is available.
- `/active`, `/queue`, and `/done` show Deluge. The owner can `/rm` a torrent.
- Every 10 minutes, while the VM is already on, finished downloads are copied onto the shelf that title already lives on (kids, anime, documentary, standup, and the others), or onto that shelf when the release name says so. Otherwise they go to the movie or show drive with enough free space (2 GB left over). A show pack that also includes a theatrical movie (path contains “movie”/“film” and no season/episode markers) splits: episodes to the show shelf, the movie to the movie shelf. A torrent labeled movie whose files are clearly a TV season pack (`SxxExx` episodes, season ≥ 1) is re-labeled as a show before shelving — it will not land under Movies. Extras/Bonus/Featurettes folders are skipped on import. The copy on the VM is then removed, and Plex scans the new folder(s). Change the `import:` folders in `config.yaml` to pick the generic drives. File paths that climb out of the download folder, or that would write outside the chosen library root, are refused.
- After Plex is serving a higher-quality upgrade, the owner can `/upgrades` and `/drop` the old copy to the Recycle Bin (not hard-deleted).
- Stuck downloads can get one alternate magnet (`boost`); siblings for the same title are cleared when an import finishes.
- Optional English sidecar subtitles via OpenSubtitles.com (`opensubtitles:` in `config.yaml`) run in the background and via CLI `subs`.
- Structured JSON events are logged on the `plex_queue.events` logger (`tidy.audit`, `tidy.apply`, `plex.refresh_all`, `import.cycle`, `import.relabel`, `upgrade.drop`, …). With `otel.enabled: true` and `pip install -e ".[otel]"`, those events (plus traces/metrics) export over OTLP to the local stack in [`observability/`](observability/) (Collector → Kafka + Prometheus/Loki/Tempo → Grafana).

Other people can request titles after you `/allow` their Telegram id. Only the owner can remove torrents, tidy/refresh the library, or change who is allowed.

## Library tidy

The owner can `/tidy` (or CLI `python -m plex_queue tidy`) to audit existing library files across all roots. Trash/move/rename are **propose-and-confirm**. With `tidy.auto: true`, orphan **scans** may run unattended after a successful import cycle — never trash/move/rename.

| Kind | What it does |
|------|----------------|
| **dupes** | Keep the best copy (height, then size); trash strong Plex-linked losers to the Recycle Bin |
| **weak** | Same trash flow for weak title-only duplicate hits (separate from `/tidy apply dupes`) |
| **scan / orphans** | Ask Plex to scan folders that have files on disk but not in the Plex index |
| **move** | Relocate misplaced titles onto the matching bucket (movies, kids, anime, documentary, standup, …) |
| **rename** | Clean **release-junk movie folders** only (e.g. `Title (2024) [1080p] [YTS.MX]` → `Title (2024)`), keeping the original filename |

### Rename rules (conservative)

- Movies only — episodes keep their season/episode wording.
- Prefer stripping junk from an existing `Title (Year) [tags]` folder so digits in titles survive (`This Is 40`, `Rush Hour 3`).
- Dotted release folders are humanized; collection packs (`Complete`, `2008-2012`, …) are left alone.
- Already-clean `Title (Year).mkv` files sitting on a bucket root are **not** wrapped into a new folder.
- Sample with `/tidy apply renames 50` before `renames all`.

### Move rules (conservative)

- Trust specialized shelves (kids, anime, christmas, documentary, standup, workouts).
- Do not yank show extras / holiday episodes into movies or christmas just because of a title keyword.
- Episode files use the show name **before** `SxxExx` (e.g. `I Spy - S01E01 - …` → show folder `I Spy`, not one folder per episode). Pack-junk or unusable heads become `Unknown Show` and moves are skipped.
- Standup classification is narrow (person + special patterns); comedy movies are not auto-filed as standup.

### List / apply / skip

Kind lists browse the ledger **without** re-auditing. Indexes match apply for that kind (priority then id).

```text
/tidy list moves
/tidy list renames 41-80
/tidy list dupes
/tidy list weak
/tidy list orphans
/tidy moves                  # list shorthand (also renames/dupes/weak)
/tidy apply <id>
/tidy apply dupes
/tidy apply weak 20
/tidy orphans                # apply orphan scans (list with: /tidy list orphans)
/tidy apply renames 50
/tidy apply moves 1-20
/tidy last                   # re-show the last apply report
/tidy skip <id>
/tidy skip renames all
/tidy skip weak all
```

Batch apply replies list each done/failed action (not only the counts). `/tidy last` re-shows that report.

Selectors: `50` | `1-100` | `1:50` | `1,5,987` | `s01` | `s01:05` | `s01e03` | `all`

Skipped and completed action ids stay sticky across re-audits so dismissed work does not come back with the same id. `tidy.history_keep` (default 2000) prunes older sticky done/skipped rows; done **moves** are always retained for recovery.

## Plex refresh

`/scan` only rereads the local Plex DB and drive walks.

`/refresh` (owner) — or CLI `python -m plex_queue refresh`:

1. Stops any in-progress Plex library scans (`DELETE /library/sections/all/refresh`).
2. Asks Plex to fully refresh every library section.
3. Posts progress (~every 20s) from Plex `/activities` (Telegram and CLI).
4. Waits at least ~10 minutes and ~3 minutes of quiet after scan activity before declaring the pass done (avoids quitting between sections).
5. Rereads the local index.

Do not put your user profile (e.g. `C:\Users\…`) in a Plex library path — full refresh will crawl it.

### After a large tidy rename batch

1. `python -m plex_queue refresh` (or `/refresh`) and wait until Plex Activity is idle.
2. `python -m plex_queue tidy` again.
3. Skip renames that target disconnected drives; re-audit when those drives are online.

## CLI

```powershell
.\.venv\Scripts\python.exe -m plex_queue              # run the bot
.\.venv\Scripts\python.exe -m plex_queue check        # connectivity / library smoke test
.\.venv\Scripts\python.exe -m plex_queue tidy         # audit (requires telegram.owner_id)
.\.venv\Scripts\python.exe -m plex_queue tidy list moves
.\.venv\Scripts\python.exe -m plex_queue tidy apply renames 50
.\.venv\Scripts\python.exe -m plex_queue tidy apply weak 20
.\.venv\Scripts\python.exe -m plex_queue tidy apply orphans
.\.venv\Scripts\python.exe -m plex_queue tidy skip renames all
.\.venv\Scripts\python.exe -m plex_queue refresh      # full Plex refresh + progress
.\.venv\Scripts\python.exe -m plex_queue boost        # stuck torrents → one alternate each
.\.venv\Scripts\python.exe -m plex_queue subs         # OpenSubtitles status (needs opensubtitles:)
.\.venv\Scripts\python.exe -m plex_queue subs once    # download one English-subtitle batch
```

## English subtitles (optional)

Add an `opensubtitles:` block to `config.yaml` (see `config.example.yaml`). Register an API consumer at [OpenSubtitles.com](https://www.opensubtitles.com/en/consumers). When enabled, a background worker fills missing English `.srt` sidecars on a timer; `subs status` / `subs once` are owner CLI helpers. Omit the block (or `enabled: false`) to disable.

## Telegram (owner extras)

`/rm`, `/rmdata`, `/scan`, `/refresh`, `/upgrades`, `/drop`, `/keep`, `/tidy …`, `/import`, `/boost`, `/subs`, `/requests`, `/allow`, `/deny`, `/users`, `/sort`

Guests who are `/allow`ed can request titles and view queue status; they cannot tidy, refresh, or remove torrents.

Guest limits (set under `telegram:` in `config.yaml`):

- `guest_hourly_limit` (default 5) counts only requests that actually add a torrent to Deluge. A title that is already on Plex, or a lookup that adds nothing, is free.
- `guest_max_active` (default 3) is how many unfinished downloads each guest may have at once. Only that guest's own downloads count, so a long queue from you or from other guests does not block them. `0` turns it off.
- `guest_lookup_limit` (default 60) is a loose per-hour guard on lookups of any outcome, there only to stop floods.

## Setup

1. In Telegram, open `@BotFather`, create a bot, and copy the token.
2. Run `scripts\setup.ps1`.
3. Edit the generated `config.yaml` with your token, private claim secret, Deluge credentials, and your own media paths. Use `config.example.yaml` as the starting template, and never commit real credentials.
4. Run `.\.venv\Scripts\python.exe -m plex_queue setup` and choose `local`, `hyperv`, or `ssh`. For SSH hosts, confirm the host-key fingerprint before it is pinned.
5. `.\.venv\Scripts\python.exe -m plex_queue check`
6. `.\.venv\Scripts\python.exe -m plex_queue`
7. Message the bot `/claim your-secret`, then `/whoami` from anyone else and `/allow` that id.

To move Deluge later, run `.\.venv\Scripts\python.exe -m plex_queue configure download`.

`scripts\install-task.ps1` starts the bot when you sign in to Windows.

### Observability (optional)

```powershell
# Run from the repository root
.\.venv\Scripts\python.exe -m pip install -e ".[otel]"
docker compose -f observability/docker-compose.yml up -d
# set otel.enabled: true in config.yaml, then restart the bot
```

Grafana on this PC is [http://127.0.0.1:3001](http://127.0.0.1:3001). A collector on another machine can use a private LAN or Tailscale `otel.endpoint`. Details in [`observability/README.md`](observability/README.md). Docker is separate from the Scheduled Task.

The Deluge password is the `localclient` value in `~/.config/deluge/auth` on the VM. The bot never needs the `.torrent` file. It sends a magnet to the daemon, and the download stays on the VM.

## Security

- Corporate-style policy and SDLC expectations: [`SECURITY.md`](SECURITY.md)
- Homelab operator disclosure / expectations: [`SECURITY_homelab.md`](SECURITY_homelab.md)

Never commit real `config.yaml`, tokens, passwords, or private keys. `data/` holds signed state (`access.json`, `tidy.json`, `imports.json`, `ssh_known_hosts`) and is gitignored.

## Development

Python 3.11+. Package layout is under `src/plex_queue/`. The development dependencies include pytest. The optional telemetry dependencies are installed with the `otel` extra.

From the repository root, using the virtual environment created by `scripts/setup.ps1`:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,otel]"
.\.venv\Scripts\python.exe -m pytest
```

### Test evidence

| Area | Representative tests |
|---|---|
| Decision rules and duplicate prevention | [test_decide.py](tests/test_decide.py), [test_titles.py](tests/test_titles.py) |
| Access control and limits | [test_access.py](tests/test_access.py), [test_guest_limits.py](tests/test_guest_limits.py) |
| Host and VM orchestration | [test_host.py](tests/test_host.py), [test_vm.py](tests/test_vm.py) |
| Library management | [test_import.py](tests/test_import.py), [test_tidy.py](tests/test_tidy.py), [test_upgrades.py](tests/test_upgrades.py) |
| Security and state integrity | [test_security_hardening.py](tests/test_security_hardening.py), [test_signed_state.py](tests/test_signed_state.py) |
| Telemetry and logging | [test_otel.py](tests/test_otel.py), [test_events.py](tests/test_events.py), [test_logsetup.py](tests/test_logsetup.py) |

The connectivity check is a separate operator smoke test against a configured environment. Unit tests do not establish that a particular Plex, Telegram, Deluge or SSH deployment is healthy.

This repo treats Bugbot + Security Review as a hard gate before commits that change behavior. See [SECURITY.md](SECURITY.md) and [SECURITY_homelab.md](SECURITY_homelab.md) for engineering and deployment expectations.
