# Changelog

## Unreleased

- Boost cleanup and upgrade retirement also refuse a torrent or file whose release name, season, or episode conflicts with the persisted label, even when the premiere year agrees.
- Year-qualified import, boost, boost cleanup, and both automatic and manual upgrade retirement now require a confirmed, non-conflicting series identity. A legacy label cannot import, boost, or retire a torrent or file that names a different series, Season 5 completion cannot remove a Season 6 peer, and yearless-folder reuse needs confirming copies on the destination drive.
- A TV request that names a premiere year, such as Doctor Who (2005) S05, only matches that series. A year after Sxx stays unclassified, so Doctor.Who.S05.2005 and Doctor.Who.S05.2010 are not treated as confirmed 2005 releases. Year-qualified searches send the title, premiere year, and season to the provider, and a matching Torznab IMDb series id can confirm an otherwise ambiguous release. Ambiguous Deluge torrents are not reported as the requested series and do not trigger a second download; the reply names the blocking torrent and how to label or remove it. `/sort <id> show <year>` can record a missing premiere year. Unconfirmed show identities are not grouped for boost cleanup. A season that already has a below-1080p copy still requires a 1080p-or-better release, including when some episodes are missing.
- Search, OpenSubtitles, and startup checks keep working when a VPN answers public hostnames with `10.x` addresses. The name is confirmed over DNS-over-HTTPS and the HTTPS client dials the public IP. Literal private IPs stay refused.
- Grafana can follow Deluge queued/active/done counts, request pipeline stages, and redacted WARNING+ bot errors. Import cycles publish a `queue.snapshot` event, and backlog gauges stay fresh between the 10-minute import ticks. Event fields and exported warnings scrub secrets and Windows library paths, including names with spaces, without treating `https://` URLs as paths.
- `otel.endpoint` may point at a private LAN or Tailscale collector, not only loopback. Public addresses and this PC are still refused, including public names that a VPN rewrites to `10.x`.
- SSH tunnels no longer treat another process's local Deluge/Jackett forwards as their own. A leftover or partial tunnel is refused, and a new tunnel is ready only when this process's SSH session owns the local listen ports.
- Download host is configurable as `local`, `hyperv`, or `ssh`. Legacy `vm:` + `deluge.ssh:` still loads as Hyper-V. `python -m plex_queue setup` and `configure download` can retarget the host after confirming the SSH fingerprint. Configure matches pinned fingerprints to the exact host, and SSH download hosts that resolve to this PC, including IPv4-mapped loopback, are refused.
- Live Plex DB reads use a WAL-aware read-only connection with busy timeout and short retries, instead of `immutable=1` (which ignored the WAL and often looked “malformed” while Plex was writing). Import upgrade/index skip notices ping once per outage, not every 10-minute cycle.
- Christmas shelf routing recognizes more movie titles (Bad Santa, Jingle All the Way, Elf, Spirited, …) for import and tidy moves, still without treating “Roman Holiday” as Christmas.
- Standup specials (George Carlin / First Last: … titles, known comedians) import and tidy onto the Standup shelf from Movies or Documentary, without yanking franchises like Star Wars.
- Standup routing keeps bio docs and Mark Twain Prize ceremonies out, and recognizes more working comedians so tidy recovery does not yank real specials back to Movies.
- Tidy recovery no longer undoes intentional Documentary→Standup moves for person specials.
- Import no longer aborts the whole cycle when a live Plex DB read returns SQLite “database disk image is malformed” (usually PMS writing). Upgrade checks skip that cycle and retry.
- Mixed show+movie packs (for example a complete series plus the theatrical movie) split on import: episodes go to the show shelf, bundled movie files go to the movie shelf.
- Hourly request budget is spent only when a request actually adds a torrent to Deluge (once per request). Titles already on Plex and lookups that add nothing no longer count. A separate loose `telegram.guest_lookup_limit` guards against lookup floods.
- `telegram.guest_max_active` now counts only the requesting guest's own unfinished torrents (recorded as `requested_by` in the signed ledger), so a long owner queue no longer blocks guests. Torrents added before this change have no recorded requester and count for nobody.
- `guest_max_active: 0` now really disables the cap (an explicit `0` used to fall back to 3).

- Bare titles are looked up on IMDB and treated as a movie or show when the match is unambiguous.
- Import copies onto an existing special shelf (kids, documentary, standup, and the others), or onto that shelf when the release name says so. Otherwise the generic movie or show drives.
- Batch `/tidy apply` (and `/tidy orphans`) lists each done/failed action; `/tidy last` re-shows that report.

## 0.1.0

### Library tidy

- Propose-and-confirm audit for duplicates, orphans/scans, misplaced moves, and layout renames.
- Renames limited to movie release-junk folders; preserve title digits; skip collection packs and clean root-level `Title (Year)` files.
- Moves trust specialized shelves; avoid yanking show extras into movies/christmas; narrower standup heuristics.
- Owner Telegram + CLI apply/skip with batch selectors; sticky skipped/done ids across re-audits.

### Plex refresh

- Owner `/refresh` and CLI `python -m plex_queue refresh`.
- Cancels in-progress PMS scans, refreshes every library section, posts `/activities` progress, then rereads the local index.
- Patient wait defaults so multi-section scans are not declared finished between libraries.

### Security / ops

- Owner-only gates for tidy apply and full refresh; Plex token not logged.
- Path confinement and symlink refusal on tidy apply unchanged.
- Documentation: README ops guide, `SECURITY_homelab.md` refresh notes, `config.example.yaml` comments.
