from __future__ import annotations

import logging
import os
import shlex
import shutil
import stat
import subprocess
from pathlib import Path

from plex_queue.sshutil import ssh_options
from plex_queue.vm import GuestAddress

log = logging.getLogger(__name__)


class TransferError(RuntimeError):
    pass


_REMOTE_COPY = r"""
import os, sys
remote = sys.argv[1]
roots = sys.argv[2:]
if not roots:
    raise SystemExit(1)
path = os.path.realpath(remote)
if not any(path == root or path.startswith(root + os.sep) for root in roots):
    raise SystemExit(1)
flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
fd = os.open(path, flags)
try:
    while True:
        chunk = os.read(fd, 1024 * 1024)
        if not chunk:
            break
        sys.stdout.buffer.write(chunk)
finally:
    os.close(fd)
""".strip()


def confined_cat_script(remote: str, allowed_roots: tuple[str, ...] | list[str]) -> str:
    """Resolve the remote path and stream it only if it stays under an allowed root.

    Uses realpath + O_NOFOLLOW so a symlink swap between check and open cannot
    redirect the read outside the download tree.
    """
    roots = [root.replace("\\", "/").rstrip("/") for root in allowed_roots if root]
    if not roots:
        raise TransferError("No download roots are configured for remote copies.")
    args = " ".join(shlex.quote(part) for part in (remote, *roots))
    return f"python3 -c {shlex.quote(_REMOTE_COPY)} {args}"


def _roots_or_fail(allowed_roots: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if allowed_roots is None:
        return ("/home/ttt/Downloads",)
    roots = tuple(root for root in allowed_roots if root)
    if not roots:
        raise TransferError("No download roots are configured for remote copies.")
    return roots


def cat_command(
    ssh: str,
    key: Path,
    user: str,
    host: str,
    remote: str,
    known_hosts: Path,
    allowed_roots: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    roots = _roots_or_fail(allowed_roots)
    return [
        ssh,
        "-i", str(key),
        *ssh_options(known_hosts),
        f"{user}@{host}",
        confined_cat_script(remote, roots),
    ]


class SshFetch:
    def __init__(
        self,
        key: Path,
        user: str,
        host: str,
        known_hosts: Path,
        ssh: str | None = None,
        run=None,
        download_roots: tuple[str, ...] | list[str] | None = None,
        address: GuestAddress | None = None,
    ):
        self.key = key
        self.user = user
        self.host = host
        self.address = address
        self.known_hosts = known_hosts
        self.ssh = ssh or shutil.which("ssh") or r"C:\Windows\System32\OpenSSH\ssh.exe"
        if run is None:
            from plex_queue.winproc import run as hidden_run

            run = hidden_run
        self.run = run
        self.download_roots = _roots_or_fail(download_roots)

    def _host(self) -> str:
        if self.address is not None and self.address.current:
            return self.address.current
        return self.host

    def fetch(self, remote: str, local: Path, size: int) -> None:
        local.parent.mkdir(parents=True, exist_ok=True)
        partial = local.with_name(local.name + ".part")
        _prepare_partial(partial)
        command = cat_command(
            self.ssh, self.key, self.user, self._host(), remote, self.known_hosts,
            self.download_roots,
        )
        handle = None
        try:
            # Exclusive create so a planted symlink cannot be opened for write.
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if nofollow:
                flags |= nofollow
            fd = os.open(os.fspath(partial), flags, 0o644)
            handle = os.fdopen(fd, "wb")
            completed = self.run(command, stdout=handle, stderr=subprocess.PIPE, check=False)
            handle.close()
            handle = None
            if completed.returncode != 0:
                detail = _stderr(completed)
                raise TransferError(_safe_remote_detail(detail) or "The copy from the VM failed.")
            try:
                info = partial.lstat()
            except FileNotFoundError as exc:
                raise TransferError("Partial copy disappeared before finish.") from exc
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise TransferError("Refusing to finish a non-regular .part path.")
            if info.st_size != size:
                raise TransferError(
                    f"Copied {info.st_size} bytes of {local.name}, expected {size}."
                )
            partial.replace(local)
        except Exception:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    log.debug("fetch.SshFetch.fetch: handled OSError", exc_info=True)
            partial.unlink(missing_ok=True)
            raise


def _prepare_partial(partial: Path) -> None:
    """Remove a leftover regular .part; refuse symlinks / odd nodes."""
    try:
        info = partial.lstat()
    except FileNotFoundError:
        log.debug("fetch._prepare_partial: handled FileNotFoundError", exc_info=True)
        return
    if stat.S_ISLNK(info.st_mode):
        raise TransferError("Refusing to write through a .part symlink.")
    if not stat.S_ISREG(info.st_mode):
        raise TransferError("Refusing to write a non-regular .part path.")
    partial.unlink()


def _stderr(completed) -> str:
    data = getattr(completed, "stderr", b"") or b""
    if isinstance(data, str):
        return data.strip()
    return data.decode("utf-8", "replace").strip()


class LocalFetch:
    """Copy a finished download that already lives on this PC."""

    def __init__(self, download_roots: tuple[str, ...] | list[str] | None = None):
        self.download_roots = _roots_or_fail(download_roots)

    def fetch(self, remote: str, local: Path, size: int) -> None:
        source = _confined_local_source(remote, self.download_roots)
        local.parent.mkdir(parents=True, exist_ok=True)
        partial = local.with_name(local.name + ".part")
        _prepare_partial(partial)
        handle = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            if nofollow:
                flags |= nofollow
            fd = os.open(os.fspath(partial), flags, 0o644)
            handle = os.fdopen(fd, "wb")
            src_fd = _open_read_nofollow(source)
            try:
                _assert_open_source_confined(src_fd, source, self.download_roots)
                identity = _file_identity(src_fd)
                while True:
                    chunk = os.read(src_fd, 1024 * 1024)
                    if not chunk:
                        break
                    handle.write(chunk)
            finally:
                os.close(src_fd)
            again = _confined_local_source(remote, self.download_roots)
            if again != source:
                raise TransferError("The download file changed during the copy.")
            check_fd = _open_read_nofollow(again)
            try:
                _assert_open_source_confined(check_fd, again, self.download_roots)
                if _file_identity(check_fd) != identity:
                    raise TransferError("The download file changed during the copy.")
            finally:
                os.close(check_fd)
            handle.close()
            handle = None
            info = partial.lstat()
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                raise TransferError("Refusing to finish a non-regular .part path.")
            if info.st_size != size:
                raise TransferError(
                    f"Copied {info.st_size} bytes of {local.name}, expected {size}."
                )
            partial.replace(local)
        except TransferError:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    log.debug("fetch.LocalFetch.fetch: handled OSError", exc_info=True)
            partial.unlink(missing_ok=True)
            raise
        except OSError as exc:
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    log.debug("fetch.LocalFetch.fetch: handled OSError", exc_info=True)
            partial.unlink(missing_ok=True)
            raise TransferError("The local copy failed.") from exc


_FILE_ATTRIBUTE_DIRECTORY = 0x10
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_GENERIC_READ = 0x80000000
_FILE_SHARE_READ = 0x00000001
_FILE_SHARE_WRITE = 0x00000002
_FILE_SHARE_DELETE = 0x00000004
_OPEN_EXISTING = 3
_INVALID_HANDLE_VALUE = -1


def _open_read_nofollow(path: Path) -> int:
    """Open a regular file without following a final symlink or reparse point."""
    if os.name == "nt":
        return _win_open_read_nofollow(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(os.fspath(path), flags)
    try:
        info = os.fstat(fd)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
            raise TransferError("Refusing to copy a non-regular download file.")
    except Exception:
        os.close(fd)
        raise
    return fd


def _win_open_read_nofollow(path: Path) -> int:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    handle = kernel32.CreateFileW(
        str(path),
        _GENERIC_READ,
        _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
        None,
        _OPEN_EXISTING,
        _FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )
    invalid = ctypes.c_void_p(-1).value
    if handle is None or int(handle) in {_INVALID_HANDLE_VALUE, invalid}:
        raise OSError(ctypes.get_last_error(), f"Could not open {path}")

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    info = _ByHandleFileInformation()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
        kernel32.CloseHandle(handle)
        raise OSError(ctypes.get_last_error(), f"Could not inspect {path}")
    if info.dwFileAttributes & _FILE_ATTRIBUTE_REPARSE_POINT:
        kernel32.CloseHandle(handle)
        raise TransferError("Refusing to copy a symlink from the download folder.")
    if info.dwFileAttributes & _FILE_ATTRIBUTE_DIRECTORY:
        kernel32.CloseHandle(handle)
        raise TransferError("Refusing to copy a non-regular download file.")
    try:
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        return msvcrt.open_osfhandle(int(handle), flags)
    except OSError:
        kernel32.CloseHandle(handle)
        raise


def _file_identity(fd: int) -> tuple[int, int, int]:
    info = os.fstat(fd)
    return (int(info.st_dev), int(info.st_ino), int(info.st_size))


def _assert_open_source_confined(
    fd: int, source: Path, allowed_roots: tuple[str, ...],
) -> None:
    final = _final_path_from_fd(fd, source)
    for root in allowed_roots:
        try:
            base = Path(root).resolve(strict=False)
        except OSError:
            continue
        if final == base or base in final.parents:
            return
    raise TransferError("The file path leaves the download folder.")


def _final_path_from_fd(fd: int, fallback: Path) -> Path:
    if os.name != "nt":
        proc = Path(f"/proc/self/fd/{fd}")
        try:
            if proc.exists():
                return Path(os.readlink(proc)).resolve(strict=False)
        except OSError:
            log.debug("fetch._final_path_from_fd: handled OSError", exc_info=True)
        return fallback.resolve(strict=False)
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetFinalPathNameByHandleW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
    ]
    kernel32.GetFinalPathNameByHandleW.restype = wintypes.DWORD
    handle = msvcrt.get_osfhandle(fd)
    size = 32768
    buf = ctypes.create_unicode_buffer(size)
    written = kernel32.GetFinalPathNameByHandleW(handle, buf, size, 0)
    if not written or written >= size:
        return fallback.resolve(strict=False)
    text = buf.value
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(text).resolve(strict=False)


def _confined_local_source(remote: str, allowed_roots: tuple[str, ...]) -> Path:
    from plex_queue.sidecars import is_link_or_junction

    path = Path(remote)
    try:
        path.lstat()
    except OSError as exc:
        raise TransferError("The file was not found in the download folder.") from exc
    try:
        if is_link_or_junction(path):
            raise TransferError("Refusing to copy a symlink from the download folder.")
        resolved = path.resolve(strict=True)
    except TransferError:
        raise
    except OSError as exc:
        raise TransferError("The file was not found in the download folder.") from exc
    if not resolved.is_file() or resolved.is_symlink():
        raise TransferError("Refusing to copy a non-regular download file.")
    for root in allowed_roots:
        root_path = Path(root)
        if os.path.lexists(root_path) and is_link_or_junction(root_path):
            raise TransferError("Refusing a download folder that is a symlink or junction.")
        try:
            base = root_path.resolve(strict=False)
        except OSError:
            continue
        if resolved == base or base in resolved.parents:
            return resolved
    raise TransferError("The file path leaves the download folder.")


def _safe_remote_detail(detail: str) -> str:
    text = (detail or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if "permission denied" in lowered:
        return "SSH authentication failed."
    if "host key verification failed" in lowered or "remote host identification has changed" in lowered:
        return "SSH host key check failed."
    if "no such file" in lowered:
        return "The file was not found on the VM."
    return "The copy from the VM failed."
