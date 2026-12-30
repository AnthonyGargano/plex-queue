from __future__ import annotations

import argparse
import logging
import sys
import threading
from pathlib import Path

from plex_queue.access import Access
from plex_queue.bot import build_application
from plex_queue.config import download_roots, load_config
from plex_queue.configure import configure_cli, setup_cli
from plex_queue.deluge_remote import Deluge, DelugeError
from plex_queue.fetch import LocalFetch, SshFetch
from plex_queue.host import DownloadHost
from plex_queue.importer import Importer, send_telegram
from plex_queue.ledger import Ledger
from plex_queue.library import Library
from plex_queue.plexscan import PlexScan, read_plex_token
from plex_queue.search import search_hits
from plex_queue.service import Service
from plex_queue.securefs import protect_dir, protect_file
from plex_queue.sshutil import adopt_pinned_address, host_pinned
from plex_queue.tidy_ledger import TidyLedger
from plex_queue.vm import GuestAddress


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # Structured JSON events (plex_queue.events) stay on the root handler as
    # one JSON object per line — ready to ship to Kafka without a second sink.
    parser = argparse.ArgumentParser(prog="plex-queue")
    parser.add_argument(
        "command",
        nargs="?",
        choices=("run", "check", "tidy", "refresh", "boost", "subs", "setup", "configure"),
        default="run",
    )
    parser.add_argument("tidy_args", nargs="*", help="tidy/subs/configure subcommand args")
    parser.add_argument("--config", default="config.yaml")
    raw = list(sys.argv[1:] if argv is None else argv)
    args, unknown = parser.parse_known_args(raw)
    if args.command in {"setup", "configure", "tidy", "subs"}:
        args.tidy_args = _subcommand_args(raw, args.command)
    elif unknown:
        parser.error("unrecognized arguments: " + " ".join(unknown))
    if args.command == "setup":
        setup_cli(Path(args.config), args.tidy_args)
        return
    if args.command == "configure":
        configure_cli(Path(args.config), args.tidy_args)
        return
    config = load_config(Path(args.config))
    protect_dir(config.data_dir)
    if args.command == "check":
        check(config)
        return
    if args.command == "tidy":
        tidy_cli(config, args.tidy_args)
        return
    if args.command == "refresh":
        refresh_cli(config)
        return
    if args.command == "boost":
        boost_cli(config)
        return
    if args.command == "subs":
        subs_cli(config, args.tidy_args)
        return
    if not config.ready:
        raise SystemExit("Put the Telegram bot token in config.yaml first.")
    if not config.setup_secret_ready:
        raise SystemExit(
            "Choose a private telegram.setup_secret (16+ characters) in config.yaml, "
            "then restart the bot."
        )
    from plex_queue import __version__
    from plex_queue.logsetup import (
        install_excepthooks,
        secret_values,
        setup_file_logging,
    )
    from plex_queue.otel_setup import setup_otel, shutdown_otel

    # Windowless task: keep handled errors and tracebacks in data/plex-queue.log.
    setup_file_logging(config.data_dir, secret_values(config))
    from plex_queue.events import set_event_secrets

    set_event_secrets(secret_values(config))
    install_excepthooks()
    address = GuestAddress(config.ssh_host)
    host = DownloadHost(config, address)
    _boot(config, address, host)
    _pin_host(config)
    _pin_current(config, address)
    setup_otel(
        enabled=config.otel_enabled,
        endpoint=config.otel_endpoint,
        service_name=config.otel_service_name,
        service_version=__version__,
        secrets=secret_values(config),
    )
    library = Library(config.plex_db, list(config.roots))
    deluge = Deluge(config, address)
    search = _Search(config, deluge)
    access = Access(config)
    ledger = Ledger(config.data_dir / "imports.json", secret=config.setup_secret)
    tidy_ledger = TidyLedger(
        config.data_dir / "tidy.json",
        secret=config.setup_secret,
        history_keep=config.tidy_history_keep,
    )
    from plex_queue.request_log import RequestOutcomeLog

    outcomes_log = RequestOutcomeLog(config.data_dir / "request_outcomes.jsonl")
    plex = PlexScan(config.plex_db, read_plex_token)
    service = Service(
        library,
        search,
        deluge,
        config.min_height,
        access,
        ledger,
        roots=config.roots,
        trash_dir=config.trash_dir,
        tidy_ledger=tidy_ledger,
        plex=plex,
        tidy_buckets=config.tidy_buckets,
        import_margin=config.import_margin,
        plex_db=config.plex_db,
        guest_max_active=config.guest_max_active,
        on_guest_add=lambda text: send_telegram(
            config.token, access.owner_id or config.owner_id, text,
        ),
        outcomes_log=outcomes_log,
    )
    subs_worker = None
    if config.opensubtitles is not None:
        from plex_queue.subs import SubsWorker

        subs_worker = SubsWorker(
            config.opensubtitles,
            config.roots,
            config.plex_db,
            config.data_dir / "subs_state.json",
            config.setup_secret,
        )
    owner_for_auto = access.owner_id or config.owner_id or 0

    def _tidy_auto_hook():
        if not config.tidy_auto or not owner_for_auto:
            return ""
        return service.tidy_auto_orphans(owner_for_auto)

    importer = Importer(
        deluge=deluge,
        ledger=ledger,
        movie_dirs=config.movie_dirs,
        show_dirs=config.show_dirs,
        margin=config.import_margin,
        transport=_transport(config, address),
        plex=plex,
        notify=lambda text: send_telegram(
            config.token, access.owner_id or config.owner_id, text,
        ),
        reachable=host.reachable,
        library=library,
        vm_name=config.host_label,
        interval=config.import_every,
        download_roots=download_roots(config),
        plex_db=config.plex_db,
        min_height=config.min_height,
        library_roots=config.roots,
        booster=lambda: service.boost_stuck(only_when_added=True),
        buckets=config.tidy_buckets,
        subs_worker=subs_worker,
        tidy_auto=_tidy_auto_hook if config.tidy_auto else None,
        trash_dir=config.trash_dir,
        auto_drop_upgrades=config.auto_drop_upgrades,
    )
    app = build_application(
        config, service, access, importer, address, subs_worker=subs_worker, host=host,
    )
    stop = threading.Event()
    threading.Thread(target=importer.serve, args=(stop,), name="plex-queue-import", daemon=True).start()
    if subs_worker is not None:
        threading.Thread(
            target=subs_worker.serve, args=(stop,), name="plex-queue-subs", daemon=True,
        ).start()
    try:
        app.run_polling(drop_pending_updates=True)
    finally:
        stop.set()
        deluge.close()
        shutdown_otel()


def _owner_service(config) -> tuple[Service, int]:
    """Build a local owner Service (no Deluge) for CLI tidy/refresh."""
    from plex_queue.access import Access as _Access

    if not config.setup_secret_ready:
        raise SystemExit(
            "Choose a private telegram.setup_secret (16+ characters) in config.yaml first."
        )
    library = Library(config.plex_db, list(config.roots))
    access = _Access(config)
    # CLI uses the configured owner id; require it so apply cannot run anonymously.
    owner = access.owner_id or config.owner_id
    if not owner:
        raise SystemExit("Set telegram.owner_id (or /claim) before using owner CLI commands.")
    ledger = Ledger(config.data_dir / "imports.json", secret=config.setup_secret)
    tidy_ledger = TidyLedger(
        config.data_dir / "tidy.json",
        secret=config.setup_secret,
        history_keep=config.tidy_history_keep,
    )
    plex = PlexScan(config.plex_db, read_plex_token)

    class _NoDeluge:
        boot_note = ""

        def list_torrents(self):
            return []

    service = Service(
        library,
        _Search(config),
        _NoDeluge(),
        config.min_height,
        access,
        ledger,
        roots=config.roots,
        trash_dir=config.trash_dir,
        tidy_ledger=tidy_ledger,
        plex=plex,
        tidy_buckets=config.tidy_buckets,
        import_margin=config.import_margin,
        plex_db=config.plex_db,
        guest_max_active=config.guest_max_active,
    )
    return service, owner


def tidy_cli(config, argv: list[str] | None = None) -> None:
    """Owner-facing local tidy without Telegram: audit / list / apply / skip."""
    argv = list(argv or [])
    service, owner = _owner_service(config)
    if not argv:
        print(service.tidy(owner, refresh=True))
        return
    verb = argv[0].lower()
    rest = " ".join(argv[1:]).strip()
    if verb in {"apply", "do"}:
        print(service.tidy_apply(rest or "", owner))
        return
    if verb in {"last", "report", "log"}:
        print(service.tidy_last(owner))
        return
    if verb in {"skip", "keep"}:
        if not rest:
            raise SystemExit("Usage: python -m plex_queue tidy skip <id>")
        print(service.tidy_skip(rest, owner))
        return
    if verb in {"list", "ls", "show"}:
        print(service.tidy_list(rest, owner))
        return
    if verb in {"moves", "renames", "dupes", "weak", "leftovers"}:
        needle = " ".join(part for part in [verb, rest] if part).strip()
        print(service.tidy_list(needle, owner))
        return
    if verb in {"refresh", "audit"}:
        print(service.tidy(owner, refresh=True))
        return
    if verb in {"orphans", "orphan"}:
        print(service.tidy_apply("orphans", owner))
        return
    raise SystemExit(
        "Usage: python -m plex_queue tidy\n"
        "       python -m plex_queue tidy list moves|renames|dupes|weak|orphans|leftovers\n"
        "       python -m plex_queue tidy apply <id|dupes|weak|orphans|…>\n"
        "       python -m plex_queue tidy last\n"
        "       python -m plex_queue tidy skip <id>"
    )


def refresh_cli(config) -> None:
    """Ask Plex Media Server to fully refresh every library section."""
    service, owner = _owner_service(config)
    print(service.refresh_plex(owner, progress=print))


def subs_cli(config, argv: list[str] | None = None) -> None:
    """Owner-facing OpenSubtitles status / one batch."""
    if config.opensubtitles is None:
        raise SystemExit(
            "opensubtitles is not configured. Add an opensubtitles block to config.yaml."
        )
    if not config.setup_secret_ready:
        raise SystemExit(
            "Choose a private telegram.setup_secret (16+ characters) in config.yaml first."
        )
    from plex_queue.access import Access as _Access
    from plex_queue.subs import SubsWorker

    access = _Access(config)
    owner = access.owner_id or config.owner_id
    if not owner:
        raise SystemExit("Set telegram.owner_id (or /claim) before using subs.")
    worker = SubsWorker(
        config.opensubtitles,
        config.roots,
        config.plex_db,
        config.data_dir / "subs_state.json",
        config.setup_secret,
    )
    argv = list(argv or [])
    verb = (argv[0].lower() if argv else "status")
    if verb in {"status", "stat", "info"}:
        print(worker.status_text())
        return
    if verb in {"once", "run", "cycle"}:
        results = worker.cycle()
        if not results:
            print("No videos needed English subtitles in this batch.")
            return
        for item in results:
            print(f"{item.status}: {item.detail}")
        print(worker.status_text())
        return
    raise SystemExit(
        "Usage: python -m plex_queue subs\n"
        "       python -m plex_queue subs status\n"
        "       python -m plex_queue subs once"
    )


def boost_cli(config) -> None:
    """Scan Deluge for stuck torrents and queue one alternate each."""
    address = GuestAddress(config.ssh_host)
    _boot(config, address, DownloadHost(config, address))
    _pin_host(config)
    if not config.setup_secret_ready:
        raise SystemExit(
            "Choose a private telegram.setup_secret (16+ characters) in config.yaml first."
        )
    library = Library(config.plex_db, list(config.roots))
    access = Access(config)
    owner = access.owner_id or config.owner_id
    if not owner:
        raise SystemExit("Set telegram.owner_id (or /claim) before using boost.")
    ledger = Ledger(config.data_dir / "imports.json", secret=config.setup_secret)
    deluge = Deluge(config)
    try:
        service = Service(
            library,
            _Search(config, deluge),
            deluge,
            config.min_height,
            access,
            ledger,
            roots=config.roots,
            trash_dir=config.trash_dir,
            plex_db=config.plex_db,
        )
        print(service.boost_stuck(owner))
    finally:
        deluge.close()


def check(config) -> None:
    address = GuestAddress(config.ssh_host)
    host = DownloadHost(config, address)
    _boot(config, address, host)
    _pin_host(config)
    library = Library(config.plex_db, list(config.roots))
    print("Reading Plex and the video drives...")
    library.refresh()
    for note in library.notes:
        print(note)
    print(f"Copies indexed: {len(library.copies)}")
    problems = []
    if not config.ready:
        problems.append("Telegram token is still the placeholder.")
    if not config.deluge_password or config.deluge_password.startswith("PUT_"):
        problems.append("Deluge password is still the placeholder.")
    if not config.setup_secret_ready:
        problems.append(
            "Choose a private telegram.setup_secret (16+ characters) before starting the bot."
        )
    if config.uses_ssh and (not config.ssh_host or config.ssh_host.startswith("PUT_")):
        problems.append("Download host is still the placeholder.")
    if config.uses_ssh and not config.ssh_key.exists():
        problems.append(f"SSH key is missing: {config.ssh_key}")
    from plex_queue.securefs import is_world_readable

    for relative in (
        "access.json", "imports.json", "tidy.json", "subs_state.json", "ssh_known_hosts",
    ):
        path = config.data_dir / relative
        if is_world_readable(path):
            problems.append(f"{path} is world-readable; tighten permissions.")
    if config.uses_ssh and config.ssh_allow_tofu:
        problems.append(
            "deluge.ssh.allow_tofu is true (MITM risk on first pin); prefer ssh-keyscan, then set false."
        )
    if problems:
        print("Deluge was not contacted:")
        for problem in problems:
            print(f"- {problem}")
        raise SystemExit(1)
    deluge = Deluge(config)
    try:
        torrents = deluge.list_torrents()
    except DelugeError as exc:
        print(exc)
        sys.exit(1)
    finally:
        deluge.close()
    print(f"Deluge connected: {len(torrents)} torrents")


def _boot(config, address: GuestAddress | None = None, host: DownloadHost | None = None) -> None:
    if config.uses_ssh and config.ssh_allow_tofu:
        logging.warning(
            "deluge.ssh.allow_tofu is enabled — first host-key pin can be MITMed; "
            "verify fingerprints, then set allow_tofu: false"
        )
    if config.tidy_auto:
        logging.info(
            "tidy.auto enabled: orphan Plex scans will run after each successful import cycle"
        )
    host = host or DownloadHost(config, address)
    logging.info("Checking %s", host.name)
    try:
        status = host.ensure_ready()
    except DelugeError as exc:
        logging.error("%s", exc)
        print(exc)
        return
    if status == "started":
        message = f"Started {host.name}."
    elif status == "local":
        message = f"{host.name} is local."
    else:
        message = f"{host.name} is running."
    logging.info(message)
    print(message)


def _pin_current(config, address: GuestAddress | None) -> None:
    """Record a DHCP address when its key matches the key already pinned."""
    if address is None:
        return
    host = address.current
    if not host or host == config.ssh_host or host_pinned(host, config.ssh_known_hosts):
        return
    if not adopt_pinned_address(host, config.ssh_known_hosts):
        raise SystemExit(
            f"{host} answered for {config.host_label}, but its SSH host key does not match the pinned key."
        )
    protect_file(config.ssh_known_hosts)
    logging.info("Pinned the existing VM host key for %s", host)


def _pin_host(config) -> None:
    if not config.uses_ssh:
        return
    if host_pinned(config.ssh_host, config.ssh_known_hosts):
        protect_file(config.ssh_known_hosts)
        logging.info("SSH host key already pinned in %s", config.ssh_known_hosts)
        return
    raise SystemExit(
        f"SSH host key for {config.ssh_host} is not pinned. "
        "Run python -m plex_queue configure download and confirm the fingerprint."
    )


def _transport(config, address: GuestAddress | None):
    roots = download_roots(config)
    if config.download_mode == "local":
        return LocalFetch(roots)
    return SshFetch(
        config.ssh_key, config.ssh_user, config.ssh_host, config.ssh_known_hosts,
        download_roots=roots,
        address=address,
    )


class _Search:
    def __init__(self, config, deluge: Deluge | None = None):
        self.config = config
        self._deluge = deluge

    def search(self, query: str, match_as: str | None = None):
        ensure = self._deluge.ensure_tunnel if self._deluge is not None else None
        return search_hits(
            query,
            self.config.search_endpoint,
            torznab=self.config.torznab,
            match_as=match_as,
            ensure_tunnel=ensure,
        )


def _subcommand_args(raw: list[str], command: str) -> list[str]:
    """Keep configure/tidy flags and values in the original command-line order."""
    try:
        start = raw.index(command) + 1
    except ValueError:
        return []
    rest: list[str] = []
    index = start
    while index < len(raw):
        item = raw[index]
        if item == "--config":
            index += 2
            continue
        if item.startswith("--config="):
            index += 1
            continue
        rest.append(item)
        index += 1
    return rest


if __name__ == "__main__":
    main()
