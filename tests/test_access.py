import hashlib
import hmac
import json
from pathlib import Path

from plex_queue.access import Access
from plex_queue.bot import Limiter
from plex_queue.config import Config
from plex_queue.sshutil import adopt_pinned_address, ensure_known_host, host_pinned, ssh_options


def test_claim_is_first_writer_wins(tmp_path):
    config = _config(tmp_path, owner_id=0)
    access = Access(config)
    assert "You are the owner" in access.claim(11)
    access.allow(99)
    assert 99 in access.allowed
    # Corporate posture: no secret-backed reclaim once an owner exists.
    assert "already has an owner" in access.claim(22)
    assert access.owner_id == 11
    assert 99 in access.allowed


def test_allow_does_not_reload_tampered_owner(tmp_path):
    config = _config(tmp_path, owner_id=0)
    access = Access(config)
    access.claim(11)
    path = config.data_dir / "access.json"
    # Unsigned / wrong-MAC file is quarantined; in-memory owner stays.
    path.write_text('{"owner_id": 99, "allowed_user_ids": [5]}', encoding="utf-8")
    assert access.allow(7) == "Allowed 7."
    assert access.owner_id == 11
    assert access.is_allowed(7)
    assert path.with_suffix(".json.bad").exists() or path.exists()


def test_unsigned_access_json_is_quarantined_when_secret_ready(tmp_path):
    config = _config(tmp_path, owner_id=0)
    path = config.data_dir / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"owner_id": 99, "allowed_user_ids": [5]}', encoding="utf-8")
    access = Access(config)
    assert access.owner_id == 0
    assert not path.exists()
    assert path.with_suffix(".json.bad").exists()
    assert "You are the owner" in access.claim(11)


def test_signed_access_json_loads(tmp_path):
    config = _config(tmp_path, owner_id=0)
    path = config.data_dir / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_signed_access(path, config.setup_secret, owner=11, allowed=[22])
    access = Access(config)
    assert access.owner_id == 11
    assert access.allowed == {22}


def test_claim_cannot_override_yaml_owner(tmp_path):
    config = _config(tmp_path, owner_id=7)
    access = Access(config)
    assert "config.yaml" in access.claim(11)
    assert access.owner_id == 7


def test_corrupt_access_json_is_quarantined(tmp_path):
    config = _config(tmp_path, owner_id=0)
    path = config.data_dir / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not-json", encoding="utf-8")
    access = Access(config)
    assert access.owner_id == 0
    assert not path.exists()
    assert path.with_suffix(".json.bad").exists()


def test_yaml_owner_wins_over_persisted_owner(tmp_path):
    config = _config(tmp_path, owner_id=7)
    path = config.data_dir / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_signed_access(path, config.setup_secret, owner=11, allowed=[22])
    access = Access(config)
    assert access.owner_id == 7
    assert access.allowed == {22}
    assert access.deny(22) == "Removed 22."


def test_removing_yaml_allowed_revokes_after_restart(tmp_path):
    path = tmp_path / "data" / "access.json"
    path.parent.mkdir(parents=True)
    secret = "secret-secret-16"
    # Guest was only ever in YAML; file stores extras separately.
    _write_signed_access(path, secret, owner=7, allowed=[])
    config = _config(tmp_path, owner_id=7, allowed=(22,))
    access = Access(config)
    assert access.is_allowed(22)
    # Persist once so access.json exists with owner 7 and no extras.
    access.allow(33)
    assert access.is_allowed(33)
    # Restart with YAML guest removed: 22 gone, /allow guest 33 remains.
    config2 = _config(tmp_path, owner_id=7, allowed=())
    access2 = Access(config2)
    assert not access2.is_allowed(22)
    assert access2.is_allowed(33)


def test_legacy_access_json_is_quarantined(tmp_path):
    config = _config(tmp_path, owner_id=0)
    path = config.data_dir / "access.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body = {"owner_id": 11, "allowed_user_ids": [22]}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body["mac"] = hmac.new(
        config.setup_secret.encode("utf-8"), payload, hashlib.sha256
    ).hexdigest()
    path.write_text(json.dumps(body, indent=2), encoding="utf-8")
    access = Access(config)
    assert access.owner_id == 0
    assert path.with_suffix(".json.bad").exists()


def test_yaml_allowed_cannot_be_denied(tmp_path):
    config = _config(tmp_path, owner_id=7, allowed=(22,))
    access = Access(config)
    assert access.is_allowed(22)
    assert "config.yaml" in access.deny(22)
    assert access.is_allowed(22)


def test_corrupt_ledger_json_is_quarantined(tmp_path):
    from plex_queue.ledger import Ledger

    path = tmp_path / "imports.json"
    path.write_text("{broken", encoding="utf-8")
    ledger = Ledger(path)
    assert ledger.states() == {}
    assert not path.exists()
    assert path.with_suffix(".json.bad").exists()


def test_blank_ssh_key_path_is_rejected(tmp_path):
    import pytest
    from plex_queue import config as config_mod

    path = tmp_path / "config.yaml"
    path.write_text(
        "telegram:\n  token: x\n  setup_secret: secret-secret-16\ndeluge:\n  ssh:\n    key_path: ''\n"
        "    host: 1.2.3.4\n    user: ttt\nlibrary:\n  roots: []\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="key_path"):
        config_mod.load_config(path)


def test_claim_attempts_have_their_own_rate_limit():
    limiter = Limiter()
    assert limiter.allow(9, 2) is True
    assert limiter.allow(9, 2) is True
    assert limiter.allow(9, 2) is False


def test_limiter_cost_blocks_collection_sweeps_sooner():
    limiter = Limiter()
    assert limiter.allow(3, 10, cost=10) is True
    assert limiter.allow(3, 10, cost=10) is False
    assert limiter.allow(3, 10, cost=1) is False


def test_host_fingerprints_match_only_the_exact_host(tmp_path):
    from plex_queue.sshutil import host_fingerprints

    known = tmp_path / "ssh_known_hosts"
    known.write_text(
        "10.0.0.1 ssh-ed25519 AAAAone\n"
        "10.0.0.10 ssh-ed25519 AAAAten\n",
        encoding="utf-8",
    )
    seen = []

    def run(command, capture_output, text, check):
        seen.append(Path(command[-1]).read_text(encoding="utf-8"))

        class Completed:
            stdout = "256 SHA256:one 10.0.0.1 (ED25519)\n"
            stderr = ""
            returncode = 0

        return Completed()

    prints = host_fingerprints("10.0.0.1", known, run=run)
    assert prints == ["256 SHA256:one 10.0.0.1 (ED25519)"]
    assert "10.0.0.1 ssh-ed25519 AAAAone" in seen[0]
    assert "10.0.0.10" not in seen[0]
    assert host_fingerprints("10.0.0.2", known, run=run) == []


def test_ssh_options_pin_to_a_dedicated_known_hosts(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    options = ssh_options(known)
    assert "StrictHostKeyChecking=yes" in options
    assert f"UserKnownHostsFile={known}" in " ".join(options)
    assert "accept-new" not in " ".join(options)
    known.write_text("100.68.195.34 ssh-ed25519 AAAAone\n", encoding="utf-8")
    pinned = " ".join(ssh_options(known))
    assert "HostKeyAlgorithms=ssh-ed25519" in pinned
    assert "UpdateHostKeys=no" in pinned


def test_ensure_known_host_writes_and_detects_the_pin(tmp_path):
    known = tmp_path / "ssh_known_hosts"

    def run(command, capture_output, text, check):
        class Completed:
            def __init__(self, stdout="", code=0):
                self.stdout = stdout
                self.stderr = ""
                self.returncode = code

        joined = " ".join(str(part) for part in command)
        if "ssh-keyscan" in joined:
            return Completed(
                "172.30.161.89 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly0000000000000000\n"
                "evil.example ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIShouldNotBePinned000000000000000000\n"
            )
        if "ssh-keygen" in joined:
            return Completed("256 SHA256:fake 172.30.161.89 (ED25519)\n")
        return Completed(code=1)

    assert ensure_known_host("172.30.161.89", known, keyscan="ssh-keyscan", run=run)
    assert host_pinned("172.30.161.89", known)
    assert "evil.example" not in known.read_text(encoding="utf-8")
    assert ensure_known_host("172.30.161.89", known, keyscan="ssh-keyscan", run=run)


_PINNED_KEY = "AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly0000000000000000"


def test_adopt_pinned_address_copies_a_matching_key(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    known.write_text(
        f"172.30.161.89 ssh-ed25519 {_PINNED_KEY}\n",
        encoding="utf-8",
    )
    called = {"n": 0}

    def probe(host):
        called["n"] += 1
        return [f"{host} ssh-ed25519 {_PINNED_KEY}"]

    assert adopt_pinned_address("172.23.33.12", known, probe=probe)
    assert host_pinned("172.23.33.12", known)
    assert host_pinned("172.30.161.89", known)
    text = known.read_text(encoding="utf-8")
    assert "evil" not in text
    assert called["n"] == 1
    assert adopt_pinned_address("172.23.33.12", known, probe=lambda _host: ["nope"])
    assert called["n"] == 1


def test_adopt_pinned_address_refuses_a_different_key(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    known.write_text(
        f"172.30.161.89 ssh-ed25519 {_PINNED_KEY}\n",
        encoding="utf-8",
    )
    before = known.read_text(encoding="utf-8")

    def probe(host):
        return [f"{host} ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIDifferentKeyNotTrusted00000000000000"]

    assert not adopt_pinned_address("172.23.33.12", known, probe=probe)
    assert known.read_text(encoding="utf-8") == before
    assert not host_pinned("172.23.33.12", known)


def test_adopt_pinned_address_does_not_probe_without_a_pin(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    known.write_text("", encoding="utf-8")

    def probe(_host):
        raise AssertionError("should not probe")

    assert not adopt_pinned_address("172.23.33.12", known, probe=probe)
    assert not adopt_pinned_address("evil.example", known, probe=probe)


def test_host_key_probe_does_not_send_a_client_key(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    known.write_text(
        f"172.30.161.89 ssh-ed25519 {_PINNED_KEY}\n",
        encoding="utf-8",
    )
    seen = {}

    def run(command, capture_output, text, check):
        seen["command"] = list(command)
        path = ""
        for part in command:
            if str(part).startswith("UserKnownHostsFile="):
                path = str(part).split("=", 1)[1]
        Path(path).write_text(
            f"172.23.33.12 ssh-ed25519 {_PINNED_KEY}\n",
            encoding="utf-8",
        )

        class Completed:
            stdout = ""
            stderr = "Permission denied"
            returncode = 255

        return Completed()

    assert adopt_pinned_address("172.23.33.12", known, ssh="ssh", run=run)
    command = seen["command"]
    assert "-i" not in command
    assert "PreferredAuthentications=none" in command
    assert "IdentitiesOnly=yes" in command
    assert not any("plex-queue_ed25519" in str(part) for part in command)


def test_ensure_known_host_tofu_requires_allow_flag(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    key = tmp_path / "key"
    key.write_text("x", encoding="utf-8")

    def run(command, capture_output, text, check):
        class Completed:
            def __init__(self, code, stdout=""):
                self.stdout = stdout
                self.stderr = ""
                self.returncode = code

        joined = " ".join(str(part) for part in command)
        if "ssh-keyscan" in joined:
            return Completed(1)
        return Completed(0)

    assert not ensure_known_host(
        "172.30.161.89",
        known,
        key=key,
        user="ttt",
        allow_tofu=False,
        keyscan="ssh-keyscan",
        ssh="ssh",
        run=run,
    )


def test_ensure_known_host_falls_back_to_a_one_time_ssh_pin(tmp_path):
    known = tmp_path / "ssh_known_hosts"
    key = tmp_path / "key"
    key.write_text("x", encoding="utf-8")
    calls = []

    def run(command, capture_output, text, check):
        calls.append(command)

        class Completed:
            def __init__(self, code, stdout=""):
                self.stdout = stdout
                self.stderr = ""
                self.returncode = code

        joined = " ".join(str(part) for part in command)
        if "ssh-keyscan" in joined:
            return Completed(1)
        if "ssh-keygen" in joined:
            return Completed(0, "256 SHA256:fake 172.30.161.89 (ED25519)\n")
        known.write_text(
            "172.30.161.89 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFakeKeyForTestsOnly0000000000000000\n",
            encoding="utf-8",
        )
        return Completed(0)

    assert ensure_known_host(
        "172.30.161.89",
        known,
        key=key,
        user="ttt",
        allow_tofu=True,
        keyscan="ssh-keyscan",
        ssh="ssh",
        run=run,
    )
    assert host_pinned("172.30.161.89", known)
    assert any("accept-new" in " ".join(command) for command in calls)


def test_search_endpoint_rejects_private_http():
    import pytest
    from plex_queue import config as config_mod

    with pytest.raises(SystemExit, match="https"):
        config_mod.validate_search_endpoint("http://apibay.org/q.php", resolve=False)
    with pytest.raises(SystemExit, match="private|special|not allowed"):
        config_mod.validate_search_endpoint("https://127.0.0.1/q.php", resolve=False)
    with pytest.raises(SystemExit, match="not allowed"):
        config_mod.validate_search_endpoint("https://foo.local/q.php", resolve=False)
    assert config_mod.validate_search_endpoint(
        "https://apibay.org/q.php", resolve=False
    ).startswith("https://")


def test_search_endpoint_rejects_cgnat_literal_and_dns(monkeypatch):
    import pytest
    from plex_queue import config as config_mod
    from plex_queue import public_dns

    with pytest.raises(SystemExit, match="private|special"):
        config_mod.validate_search_endpoint("https://100.64.0.1/q.php", resolve=False)
    with pytest.raises(SystemExit, match="private|special"):
        config_mod.validate_search_endpoint("https://[::ffff:100.64.0.1]/q.php", resolve=False)
    monkeypatch.setattr(
        public_dns.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, 0, ("100.64.0.1", 443))],
    )
    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], True))
    with pytest.raises(SystemExit, match="private|special"):
        config_mod.validate_search_endpoint("https://tailscale.example/q.php", resolve=True)


def test_search_endpoint_rejects_dns_to_private(monkeypatch):
    import pytest
    from plex_queue import config as config_mod
    from plex_queue import public_dns

    monkeypatch.setattr(
        public_dns.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, 0, ("10.0.0.8", 443))],
    )
    monkeypatch.setattr(public_dns, "_doh_public_addresses", lambda host: ([], True))
    with pytest.raises(SystemExit, match="private|special"):
        config_mod.validate_search_endpoint("https://evil.example/q.php", resolve=True)


def test_search_endpoint_accepts_vpn_dns_when_doh_is_public(monkeypatch):
    from plex_queue import config as config_mod
    from plex_queue import public_dns

    monkeypatch.setattr(
        public_dns.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, 0, ("10.0.1.112", 443))],
    )
    monkeypatch.setattr(
        public_dns, "_doh_public_addresses", lambda host: (["104.21.62.171"], True),
    )
    assert config_mod.validate_search_endpoint(
        "https://apibay.org/q.php", resolve=True
    ).startswith("https://")


def test_resolve_public_ip_prefers_ipv4_system_answer(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        public_dns.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [
            (0, 0, 0, 0, ("2606:4700:4700::1111", 443, 0, 0)),
            (0, 0, 0, 0, ("104.21.62.171", 443)),
        ],
    )
    assert public_dns.resolve_public_ip("apibay.org") == "104.21.62.171"


def test_doh_malformed_status_fails_closed(monkeypatch):
    from plex_queue import public_dns

    class _Resp:
        status = 200

        def read(self, _n):
            return b'{"Status":"nope","Answer":"bad"}'

        def close(self):
            return None

    class _Conn:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            return None

        def getresponse(self):
            return _Resp()

        def close(self):
            return None

    monkeypatch.setattr(public_dns, "_DohHTTPSConnection", _Conn)
    assert public_dns._doh_query("1.1.1.1", "apibay.org", "A") is None


def test_resolve_public_ip_pins_doh_address_not_vpn_answer(monkeypatch):
    from plex_queue import public_dns

    monkeypatch.setattr(
        public_dns.socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(0, 0, 0, 0, ("10.0.1.112", 443))],
    )
    monkeypatch.setattr(
        public_dns, "_doh_public_addresses", lambda host: (["104.21.62.171"], True),
    )
    assert public_dns.resolve_public_ip("apibay.org") == "104.21.62.171"


def test_doh_nxdomain_is_a_completed_empty_lookup(monkeypatch):
    from plex_queue import public_dns

    class _Resp:
        status = 200

        def read(self, _n):
            return b'{"Status":3}'

        def close(self):
            return None

    class _Conn:
        def __init__(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            return None

        def getresponse(self):
            return _Resp()

        def close(self):
            return None

    monkeypatch.setattr(public_dns, "_DohHTTPSConnection", _Conn)
    assert public_dns._doh_query("1.1.1.1", "missing.example", "A") == []


def test_doh_timeout_does_not_fall_through_to_ipv6(monkeypatch):
    from plex_queue import public_dns

    calls = []

    def fake_query(server, host, record_type):
        calls.append(record_type)
        if record_type == "A":
            return None
        return ["2001:db8::1"]

    monkeypatch.setattr(public_dns, "_doh_query", fake_query)
    found, ok = public_dns._doh_public_addresses("apibay.org")
    assert found == []
    assert ok is False
    assert "AAAA" not in calls


def test_short_setup_secret_is_rejected(tmp_path):
    import pytest
    from plex_queue import config as config_mod

    path = tmp_path / "config.yaml"
    path.write_text(
        "telegram:\n  token: x\n  setup_secret: short\ndeluge:\n  ssh:\n"
        "    key_path: key\n    host: 1.2.3.4\n    user: ttt\nlibrary:\n  roots: []\n",
        encoding="utf-8",
    )
    with pytest.raises(SystemExit, match="setup_secret"):
        config_mod.load_config(path)


def _write_signed_access(path: Path, secret: str, owner: int, allowed: list[int]) -> None:
    body = {"owner_id": owner, "extra_allowed_user_ids": sorted(allowed)}
    payload = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    body["mac"] = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    path.write_text(json.dumps(body, indent=2), encoding="utf-8")


def _config(tmp_path: Path, owner_id: int = 0, allowed: tuple[int, ...] = ()) -> Config:
    return Config(
        path=tmp_path / "config.yaml",
        token="x",
        setup_secret="secret-secret-16",
        owner_id=owner_id,
        allowed_user_ids=allowed,
        deluge_username="localclient",
        deluge_password="pw",
        deluge_download_location="",
        ssh_host="172.30.161.89",
        ssh_user="ttt",
        ssh_key=tmp_path / "key",
        ssh_local_port=15884,
        ssh_remote_port=58846,
        ssh_known_hosts=tmp_path / "ssh_known_hosts",
        ssh_allow_tofu=False,
        min_height=1080,
        plex_db=None,
        roots=(),
        search_endpoint="https://apibay.org/q.php",
        vm_name="UbuntuClean",
        data_dir=tmp_path / "data",
        movie_dirs=(),
        show_dirs=(),
        trash_dir=None,
        import_margin=0,
        import_every=600,
        tidy_auto=False,
        tidy_history_keep=2000,
        tidy_buckets={},
        guest_hourly_limit=5,
        guest_max_active=3,
        otel_enabled=False,
        otel_endpoint="http://127.0.0.1:4317",
        otel_service_name="plex-queue",
    )
