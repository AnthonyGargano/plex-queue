from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import yaml

from plex_queue.config import DOWNLOAD_MODES, _expand, load_config, validate_download_host
from plex_queue.securefs import protect_file
from plex_queue.sshutil import host_fingerprints, host_pinned

_EXAMPLE = Path(__file__).resolve().parents[2] / "config.example.yaml"


def setup_cli(config_path: Path, argv: list[str] | None = None) -> None:
    """Create config.yaml if needed, then run the download-host configure flow."""
    if not config_path.exists():
        example = config_path.parent / "config.example.yaml"
        if not example.exists():
            example = _EXAMPLE
        if not example.exists():
            raise SystemExit("config.example.yaml is missing.")
        shutil.copyfile(example, config_path)
        print(f"Created {config_path} from the example.")
    args = list(argv or [])
    if not args or args[0].startswith("-"):
        args = ["download", *args]
    configure_cli(config_path, args)


def configure_cli(config_path: Path, argv: list[str] | None = None) -> None:
    argv = list(argv or [])
    if not config_path.exists():
        raise SystemExit(f"Missing {config_path}. Run python -m plex_queue setup first.")
    verb = (argv[0].lower() if argv else "show")
    rest = argv[1:]
    if verb in {"show", "status", "current"}:
        _show(config_path)
        return
    if verb in {"download", "host", "deluge"}:
        _configure_download(config_path, rest)
        return
    raise SystemExit(
        "Usage: python -m plex_queue configure\n"
        "       python -m plex_queue configure download --mode ssh --name xtern --host 100.x.x.x\n"
        "       python -m plex_queue setup"
    )


def _posix_download_location(config_path: Path, current) -> str:
    """Keep a custom remote folder even after a local-mode Windows path was saved."""
    candidates = [getattr(current, "deluge_download_location", "")]
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    download = raw.get("download") if isinstance(raw.get("download"), dict) else {}
    deluge = raw.get("deluge") or {}
    candidates.extend(
        [
            download.get("download_location"),
            deluge.get("download_location"),
        ]
    )
    for candidate in candidates:
        text = str(candidate or "").replace("\\", "/")
        if text.startswith("/"):
            return str(candidate)
    return "/home/ttt/Downloads"


def _load_for_configure(config_path: Path):
    """Load config, or a download-only view when the current file cannot validate."""
    try:
        return load_config(config_path)
    except SystemExit:
        return _partial_download_config(config_path)


def _partial_download_config(config_path: Path) -> SimpleNamespace:
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    download = raw.get("download") if isinstance(raw.get("download"), dict) else {}
    deluge = raw.get("deluge") or {}
    ssh = deluge.get("ssh") or {}
    vm = raw.get("vm") or {}
    library = raw.get("library") or {}
    mode = str(download.get("mode") or "hyperv").strip().lower() or "hyperv"
    if mode not in DOWNLOAD_MODES:
        mode = "hyperv"
    name = str(download.get("name") or vm.get("name") or "").strip()
    host = str(download.get("host") or ssh.get("host") or "").strip()
    user = str(download.get("user") or ssh.get("user") or "ttt").strip()
    key = _expand(str(download.get("key_path") or ssh.get("key_path") or ""))
    known = str(download.get("known_hosts") or ssh.get("known_hosts") or "")
    known_path = _expand(known) if known else config_path.parent / "data" / "ssh_known_hosts"
    location = str(
        download.get("download_location") or deluge.get("download_location") or ""
    )
    roots = tuple(_expand(str(item)) for item in (library.get("roots") or []))
    incoming = raw.get("import") or {}
    tidy = raw.get("tidy") or {}
    movie_dirs = tuple(_expand(str(item)) for item in (incoming.get("movies") or []))
    show_dirs = tuple(_expand(str(item)) for item in (incoming.get("shows") or []))
    trash_dir = _expand(str(incoming["trash_dir"])) if incoming.get("trash_dir") else None
    buckets = {}
    if isinstance(tidy.get("buckets"), dict):
        buckets = {
            str(name): tuple(_expand(str(item)) for item in (values or []))
            for name, values in tidy.get("buckets").items()
        }
    vm_name = str(download.get("vm_name") or vm.get("name") or name or "UbuntuClean")
    return SimpleNamespace(
        download_mode=mode,
        download_name=name,
        host_label=name or vm_name or "download host",
        uses_ssh=mode != "local",
        ssh_host=host,
        ssh_user=user,
        ssh_key=key,
        ssh_local_port=int(download.get("local_port") or ssh.get("local_port") or 15884),
        ssh_remote_port=int(download.get("remote_port") or ssh.get("remote_port") or 58846),
        ssh_known_hosts=known_path,
        ssh_allow_tofu=bool(
            download.get("allow_tofu")
            if "allow_tofu" in download
            else ssh.get("allow_tofu") or False
        ),
        vm_name=vm_name,
        deluge_download_location=location,
        roots=roots,
        movie_dirs=movie_dirs,
        show_dirs=show_dirs,
        trash_dir=trash_dir,
        tidy_buckets=buckets,
    )


def _show(config_path: Path) -> None:
    config = _load_for_configure(config_path)
    print(f"Download mode: {config.download_mode}")
    print(f"Download host: {config.host_label}")
    if config.uses_ssh:
        print(f"SSH: {config.ssh_user}@{config.ssh_host}")
        pinned = host_pinned(config.ssh_host, config.ssh_known_hosts)
        print("SSH host key: pinned" if pinned else "SSH host key: not pinned")
    else:
        print(f"Deluge: 127.0.0.1:{config.ssh_remote_port}")
    if config.deluge_download_location:
        print(f"Download folder: {config.deluge_download_location}")


def _configure_download(config_path: Path, argv: list[str]) -> None:
    flags = _parse_flags(argv)
    current = _load_for_configure(config_path)
    mode = (flags.get("mode") or _ask("Download mode (local/hyperv/ssh)", current.download_mode)).strip().lower()
    if mode not in DOWNLOAD_MODES:
        raise SystemExit("download.mode must be local, hyperv, or ssh.")
    name = flags.get("name") or _ask("Name for this download host", current.host_label)
    block: dict = {"mode": mode, "name": name}
    if mode == "local":
        default_location = current.deluge_download_location or ""
        if default_location.replace("\\", "/").startswith("/"):
            default_location = ""
        location = flags.get("download-location") or _ask(
            "Local Deluge download folder",
            default_location,
        )
        if not location:
            raise SystemExit("Local mode needs a download folder.")
        from plex_queue.config import _protected_library_paths, _reject_unsafe_local_download

        _reject_unsafe_local_download(
            location,
            _protected_library_paths(
                tuple(getattr(current, "roots", ()) or ()),
                tuple(getattr(current, "movie_dirs", ()) or ()),
                tuple(getattr(current, "show_dirs", ()) or ()),
                getattr(current, "trash_dir", None),
                dict(getattr(current, "tidy_buckets", {}) or {}),
            ),
        )
        block["download_location"] = location
        block["remote_port"] = current.ssh_remote_port
    else:
        default_host = (
            ""
            if current.ssh_host in {"", "127.0.0.1"} or str(current.ssh_host).startswith("PUT_")
            else current.ssh_host
        )
        host = flags.get("host") or _ask("SSH host or Tailscale IP", default_host)
        host = validate_download_host(host)
        user = flags.get("user") or _ask("SSH user", current.ssh_user or "ttt")
        default_key = str(current.ssh_key) if current.ssh_key and str(current.ssh_key) not in {".", ""} else "%USERPROFILE%\\.ssh\\plex-queue_ed25519"
        key_path = flags.get("key-path") or default_key
        location = flags.get("download-location") or ""
        if not location:
            location = _posix_download_location(config_path, current)
        if not location.replace("\\", "/").startswith("/"):
            raise SystemExit("Remote download folder must be a POSIX path such as /home/ttt/Downloads.")
        block.update(
            {
                "host": host,
                "user": user,
                "key_path": key_path,
                "local_port": current.ssh_local_port,
                "remote_port": current.ssh_remote_port,
                "known_hosts": str(current.ssh_known_hosts),
                "allow_tofu": current.ssh_allow_tofu,
                "download_location": location,
            }
        )
        if mode == "hyperv":
            block["vm_name"] = flags.get("vm-name") or _ask("Hyper-V VM name", current.vm_name)
        known_hosts = current.ssh_known_hosts
        previous_pins = known_hosts.read_text(encoding="utf-8") if known_hosts.exists() else None
        try:
            _confirm_and_pin(
                host,
                known_hosts,
                fingerprint=flags.get("fingerprint") or "",
                assume_yes=flags.get("yes") == "true",
            )
            _write_download_block(config_path, block)
        except BaseException:
            if previous_pins is None:
                known_hosts.unlink(missing_ok=True)
            else:
                known_hosts.parent.mkdir(parents=True, exist_ok=True)
                known_hosts.write_text(previous_pins, encoding="utf-8")
                protect_file(known_hosts)
            raise
        print(f"Wrote download settings to {config_path}.")
        print("Run python -m plex_queue check next.")
        return
    _write_download_block(config_path, block)
    print(f"Wrote download settings to {config_path}.")
    print("Run python -m plex_queue check next.")


def _confirm_and_pin(
    host: str,
    known_hosts: Path,
    *,
    fingerprint: str,
    assume_yes: bool,
) -> None:
    probed_lines, probed = _probe_keys_and_fingerprints(host)
    if not probed:
        if host_pinned(host, known_hosts):
            prints = host_fingerprints(host, known_hosts)
            print(
                "SSH host key already pinned"
                + (f": {'; '.join(prints)}" if prints else ".")
                + " The host did not answer, so the existing pin was kept."
            )
            return
        raise SystemExit(
            f"Could not read the SSH host key for {host}. "
            "Check that the host is up and reachable."
        )
    if host_pinned(host, known_hosts) and _pinned_key_matches(host, known_hosts, probed):
        prints = host_fingerprints(host, known_hosts)
        print("SSH host key already pinned" + (f": {'; '.join(prints)}" if prints else "."))
        return
    if host_pinned(host, known_hosts):
        print("The live SSH host key does not match the pinned key.")
    print(
        "Compare this fingerprint with the download host itself, "
        "for example: ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub"
    )
    expected = (fingerprint or "").strip()
    if expected:
        typed = expected
        if not _fingerprint_matches(typed, probed):
            raise SystemExit("The given fingerprint does not match the host key.")
    elif assume_yes:
        raise SystemExit("Refusing to pin a new host key without --fingerprint.")
    else:
        typed = input(
            "Type the SHA256 fingerprint from the download host, not from this prompt: "
        ).strip()
        if not _fingerprint_matches(typed, probed):
            raise SystemExit("Fingerprint did not match. Host key was not pinned.")
    confirmed_lines = _lines_for_fingerprint(probed_lines, probed, typed)
    if not confirmed_lines:
        raise SystemExit("Fingerprint did not match. Host key was not pinned.")
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    known_hosts.write_text("", encoding="utf-8")
    _write_probed_keys(host, known_hosts, confirmed_lines)
    protect_file(known_hosts)
    print(f"Pinned the SSH host key for {host}.")


def _sha256_tokens(items: list[str]) -> set[str]:
    tokens = set()
    for item in items:
        for part in item.replace("(", " ").replace(")", " ").split():
            if part.startswith("SHA256:") and len(part) >= 20:
                tokens.add(part)
    return tokens


def _pinned_key_matches(host: str, known_hosts: Path, probed: list[str]) -> bool:
    pinned = _sha256_tokens(host_fingerprints(host, known_hosts))
    live = _sha256_tokens(probed)
    return bool(pinned and live and pinned <= live)


def _lines_for_fingerprint(lines: list[str], prints: list[str], typed: str) -> list[str]:
    """Keep only the probed key whose fingerprint the operator confirmed."""
    matched = []
    for line, fingerprint in zip(lines, prints):
        if _fingerprint_matches(typed, [fingerprint]):
            matched.append(line)
    return matched


def _drop_host_keys(host: str, known_hosts: Path) -> None:
    if not known_hosts.exists():
        return
    needle = host.strip().lower()
    stale: set[tuple[str, str]] = set()
    rows = []
    for line in known_hosts.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        names = parts[0].lower().split(",") if parts else []
        rows.append((line, parts, names))
        if needle in names and len(parts) >= 3:
            stale.add((parts[1], parts[2]))
    kept = []
    for line, parts, names in rows:
        if needle in names:
            continue
        if len(parts) >= 3 and (parts[1], parts[2]) in stale:
            continue
        kept.append(line)
    known_hosts.write_text(("\n".join(kept) + "\n") if kept else "", encoding="utf-8")


def _fingerprint_matches(typed: str, probed: list[str]) -> bool:
    """Accept only an exact SHA256 fingerprint, never a substring or empty reply."""
    text = (typed or "").strip()
    token = ""
    for part in text.replace("(", " ").replace(")", " ").split():
        if part.startswith("SHA256:") and len(part) >= 20:
            token = part
            break
    if not token:
        return False
    allowed = set()
    for item in probed:
        for part in item.split():
            if part.startswith("SHA256:"):
                allowed.add(part)
    return token in allowed


def _probe_keys_and_fingerprints(host: str) -> tuple[list[str], list[str]]:
    from plex_queue.sshutil import _default_keyscan, _probe_host_keys
    from plex_queue.winproc import run as hidden_run

    raw_lines: list[str] = []
    scanner = shutil.which("ssh-keyscan") or _default_keyscan()
    if scanner and (not Path(scanner).is_absolute() or Path(scanner).exists()):
        completed = hidden_run(
            [scanner, "-T", "8", host],
            capture_output=True,
            text=True,
            check=False,
        )
        raw_lines.extend(
            line.strip()
            for line in (completed.stdout or "").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        )
    raw_lines.extend(_probe_host_keys(host, ssh=None, run=None))
    lines = []
    prints = []
    seen: set[tuple[str, str]] = set()
    for line in raw_lines:
        parts = line.split()
        if len(parts) < 3 or parts[0].startswith("|"):
            continue
        names = parts[0].lower().split(",")
        if host.strip().lower() not in names and parts[0] not in {host, f"[{host}]"}:
            continue
        key = (parts[1], parts[2])
        if key in seen:
            continue
        try:
            digest = hashlib.sha256(_b64decode(parts[2])).digest()
        except (ValueError, TypeError):
            continue
        seen.add(key)
        lines.append(f"{host} {parts[1]} {parts[2]}")
        prints.append(f"{parts[1]} SHA256:{_b64(digest)} {host}")
    return lines, prints


def _write_probed_keys(host: str, known_hosts: Path, lines: list[str]) -> None:
    from plex_queue.sshutil import _append_lines

    if not lines:
        raise SystemExit(f"Could not pin the SSH host key for {host}.")
    known_hosts.parent.mkdir(parents=True, exist_ok=True)
    _append_lines(known_hosts, lines)
    if not host_pinned(host, known_hosts):
        raise SystemExit(f"Could not pin the SSH host key for {host}.")


def _write_download_block(config_path: Path, block: dict) -> None:
    original = config_path.read_text(encoding="utf-8")
    backup_dir = config_path.parent / "data"
    from plex_queue.securefs import protect_dir

    protect_dir(backup_dir)
    backup = backup_dir / "config.yaml.bak"
    backup.write_text(original, encoding="utf-8")
    protect_file(backup)
    updated = _upsert_top_level_block(original, "download", block)
    _atomic_write(config_path, updated)
    try:
        load_config(config_path)
    except SystemExit as exc:
        if not _download_block_usable(config_path):
            _atomic_write(config_path, original)
            raise
        print(f"Download settings were saved, but the rest of config.yaml still fails: {exc}")


def _atomic_write(path: Path, text: str) -> None:
    """Replace ``path`` only after the new contents are fully written."""
    data_dir = path.parent / "data"
    from plex_queue.securefs import protect_dir

    protect_dir(data_dir)
    temporary = data_dir / f"{path.name}.tmp"
    try:
        temporary.write_text(text, encoding="utf-8")
        protect_file(temporary)
        os.replace(temporary, path)
        protect_file(path)
    except Exception:
        if temporary.exists():
            temporary.unlink()
        raise


def _download_block_usable(config_path: Path) -> bool:
    """True when the written download block itself can be read."""
    try:
        current = _partial_download_config(config_path)
        if current.download_mode == "local":
            from plex_queue.config import _protected_library_paths, _reject_unsafe_local_download

            _reject_unsafe_local_download(
                current.deluge_download_location,
                _protected_library_paths(
                    tuple(current.roots),
                    tuple(current.movie_dirs),
                    tuple(current.show_dirs),
                    current.trash_dir,
                    dict(current.tidy_buckets),
                ),
            )
            return True
        if current.ssh_host and not str(current.ssh_host).startswith("PUT_"):
            validate_download_host(current.ssh_host)
        if not str(current.ssh_user or "").strip():
            return False
        from plex_queue.config import _ssh_key

        _ssh_key(current.ssh_key, required=True)
        location = str(current.deluge_download_location or "").strip()
        if location:
            from plex_queue.config import _require_posix_download_location

            _require_posix_download_location(location)
        return bool(current.ssh_host)
    except SystemExit:
        return False


def _upsert_top_level_block(text: str, key: str, mapping: dict) -> str:
    rendered = yaml.safe_dump({key: mapping}, sort_keys=False, default_flow_style=False)
    lines = text.splitlines(keepends=True)
    start = None
    end = len(lines)
    for index, line in enumerate(lines):
        if start is None and line.startswith(f"{key}:"):
            start = index
            continue
        if start is not None and line and not line[0].isspace() and not line.startswith("#"):
            end = index
            break
    block = rendered if rendered.endswith("\n") else rendered + "\n"
    if start is None:
        prefix = text if text.endswith("\n") or not text else text + "\n"
        return prefix + "\n" + block
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _parse_flags(argv: list[str]) -> dict[str, str]:
    flags: dict[str, str] = {}
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--yes":
            flags["yes"] = "true"
            index += 1
            continue
        if item.startswith("--") and index + 1 < len(argv):
            flags[item[2:]] = argv[index + 1]
            index += 2
            continue
        raise SystemExit(f"Unknown configure argument: {item}")
    return flags


def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    typed = input(f"{prompt}{suffix}: ").strip()
    return typed or default


def _b64decode(value: str) -> bytes:
    import base64

    padding = "=" * (-len(value) % 4)
    return base64.b64decode(value + padding)


def _b64(raw: bytes) -> str:
    import base64

    return base64.b64encode(raw).decode("ascii").rstrip("=")
