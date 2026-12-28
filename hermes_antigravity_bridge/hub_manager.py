"""Process supervisor for local `agy --hub` on the same Linux host."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

from hermes_antigravity_bridge import PLUGIN_ID, load_plugin_config

_TOKEN_RE = re.compile(
    r"https?://(?:127\.0\.0\.1|localhost):(\d+)/(?:[^\s#]*)?#t=([A-Za-z0-9._~%+/=-]+)"
)
_REDACT_RE = re.compile(
    r"((?:#t=|#token=|[?&]t=|Authorization:\s*Bearer\s+))([A-Za-z0-9._~%+/=-]+)",
    re.IGNORECASE,
)
_LOG_MAX_BYTES = 5 * 1024 * 1024
_TAIL_WINDOW_BYTES = 64 * 1024
_MAX_PIPE_LINE_BYTES = 65536
_VERSION_CACHE_TTL_S = 60.0
_VERSION_CACHE: dict[tuple[str, int, int], tuple[float, str | None]] = {}
_VERSION_CACHE_LOCK = threading.Lock()

_SENSITIVE_ENV_PREFIXES = (
    "HERMES_DASHBOARD_",
    "HERMES_GATEWAY_",
    "HERMES_WEBAPP_",
    "HERMES_API_",
    "HERMES_AUTH_",
    "AWS_SECRET_",
    "AWS_SESSION_",
)
_SENSITIVE_ENV_SUFFIXES = (
    "_SESSION_TOKEN",
    "_PASSWORD",
    "_SECRET",
    "_PRIVATE_KEY",
)
_SENSITIVE_ENV_NAMES = frozenset(
    {
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "CLOUDFLARE_API_TOKEN",
    }
)


class HubManagerError(RuntimeError):
    """Raised when `agy --hub` cannot be located, started, or probed."""


def _sanitized_subprocess_env() -> dict[str, str]:
    """Return a copy of os.environ with common Hermes/cloud secret variables removed."""
    out: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if ku in _SENSITIVE_ENV_NAMES:
            continue
        if any(ku.startswith(pref) for pref in _SENSITIVE_ENV_PREFIXES):
            continue
        if any(ku.endswith(suf) for suf in _SENSITIVE_ENV_SUFFIXES):
            continue
        out[k] = v
    return out


def _atomic_write_secret(path: Path, text: str, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _rotate_log_if_needed(log_path: Path) -> None:
    try:
        st = os.lstat(log_path)
    except OSError:
        return
    if stat.S_ISLNK(st.st_mode):
        raise HubManagerError(f"Refusing symlinked log file: {log_path}")
    if st.st_size >= _LOG_MAX_BYTES:
        backup = log_path.with_name(log_path.name + ".1")
        try:
            os.replace(log_path, backup)
        except OSError:
            pass


def _append_redacted_log(log_path: Path, line: str) -> None:
    sanitized = _REDACT_RE.sub(r"\1<REDACTED>", line)
    log_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _rotate_log_if_needed(log_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(log_path), flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        data = sanitized.encode("utf-8", errors="replace")
        view = memoryview(data)
        total = 0
        while total < len(data):
            written = os.write(fd, view[total:])
            if written <= 0:
                break
            total += written
    finally:
        os.close(fd)


def _tail_file(path: Path, max_lines: int = 30, max_bytes: int = _TAIL_WINDOW_BYTES) -> str:
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            size = os.fstat(fd).st_size
            if size > max_bytes:
                os.lseek(fd, size - max_bytes, os.SEEK_SET)
            raw = os.read(fd, max_bytes)
        finally:
            os.close(fd)
        lines = raw.decode("utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-max_lines:])


def find_agy_bin(configured: str = "", *, explicit: bool = False) -> str | None:
    """Locate the `agy` binary. When *explicit* is True, do not fall back to PATH."""
    candidates: list[str] = []
    if configured:
        candidates.append(str(Path(configured).expanduser()))
    if not explicit:
        which_hit = shutil.which("agy")
        if which_hit:
            candidates.append(which_hit)
        candidates.extend(
            [
                str(Path.home() / ".local" / "bin" / "agy"),
                "/usr/local/bin/agy",
                "/usr/bin/agy",
            ]
        )
    seen: set[str] = set()
    for cand in candidates:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    return None


def get_agy_version(agy_bin: str) -> str | None:
    """Return cached `agy --version` output keyed by (path, mtime_ns, size)."""
    try:
        st = os.stat(agy_bin)
        cache_key = (agy_bin, st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    now = time.monotonic()
    with _VERSION_CACHE_LOCK:
        hit = _VERSION_CACHE.get(cache_key)
        if hit and (now - hit[0]) < _VERSION_CACHE_TTL_S:
            return hit[1]
    version: str | None = None
    try:
        proc = subprocess.run(
            [agy_bin, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=_sanitized_subprocess_env(),
        )
        out = (proc.stdout or proc.stderr or "").strip()
        version = out.splitlines()[0].strip()[:128] if out else None
    except Exception:
        version = None
    with _VERSION_CACHE_LOCK:
        _VERSION_CACHE[cache_key] = (now, version)
    return version


def is_port_open(host: str, port: int, timeout_s: float = 0.25) -> bool:
    """True when a TCP socket accepts connections on `(host, port)`."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _is_valid_pid(pid: Any) -> bool:
    return isinstance(pid, int) and not isinstance(pid, bool) and pid > 0


def _pid_alive(pid: int) -> bool:
    if not _is_valid_pid(pid):
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _pid_looks_like_agy_hub(pid: int, expected_port: int | None = None) -> bool:
    """Verify via /proc/<pid> that *pid* is owned by this UID and matches `agy --hub --hub-port`."""
    if not _is_valid_pid(pid):
        return False
    proc_dir = Path(f"/proc/{pid}")
    try:
        st = proc_dir.stat()
        if st.st_uid != os.getuid():
            return False
        raw = (proc_dir / "cmdline").read_bytes()
    except OSError:
        return False
    args = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
    if "--hub" not in args or "--hub-port" not in args:
        return False
    if expected_port is not None:
        idx = args.index("--hub-port")
        if idx + 1 >= len(args) or args[idx + 1] != str(expected_port):
            return False
    return True


class HubManager:
    """Supervises a local `agy --hub` process on 127.0.0.1."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        self._overrides = dict(config) if config else None
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None
        self._pipe_stop_event: threading.Event | None = None

    def _cfg(self) -> dict[str, Any]:
        return load_plugin_config(self._overrides)

    def _data_dir(self, cfg: dict[str, Any]) -> Path:
        data_dir = Path(cfg["hermes_home"]) / "plugin-data" / PLUGIN_ID
        if data_dir.is_symlink():
            raise HubManagerError(f"Refusing symlinked plugin data directory: {data_dir}")
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(data_dir, 0o700)
        except OSError:
            pass
        return data_dir

    @contextlib.contextmanager
    def _file_lock(self, data_dir: Path) -> Iterator[None]:
        lock_path = data_dir / "hub.lock"
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)

    def _token_path(self, data_dir: Path) -> Path:
        return data_dir / "hub-token"

    def _state_path(self, data_dir: Path) -> Path:
        return data_dir / "hub-state.json"

    def _log_path(self, data_dir: Path) -> Path:
        return data_dir / "agy-hub.log"

    def read_token(self) -> str:
        cfg = self._cfg()
        token_path = self._token_path(self._data_dir(cfg))
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(token_path), flags)
            try:
                return os.read(fd, 4096).decode("utf-8", errors="replace").strip()
            finally:
                os.close(fd)
        except OSError:
            return ""

    def _read_state(self, data_dir: Path) -> dict[str, Any]:
        state_path = self._state_path(data_dir)
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(str(state_path), flags)
            try:
                raw = os.read(fd, 16384).decode("utf-8", errors="replace")
            finally:
                os.close(fd)
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_state(self, data_dir: Path, state: dict[str, Any]) -> None:
        _atomic_write_secret(
            self._state_path(data_dir),
            json.dumps(state, indent=2) + "\n",
            mode=0o600,
        )

    def _clear_runtime_files(self, data_dir: Path) -> None:
        for p in (self._token_path(data_dir), self._state_path(data_dir)):
            try:
                p.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    def _reap_managed_if_needed(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is not None:
            self._proc = None

    def _status_unlocked(self, cfg: dict[str, Any], data_dir: Path) -> dict[str, Any]:
        self._reap_managed_if_needed()
        port = int(cfg["hub_port"])
        token = self.read_token()
        state = self._read_state(data_dir)

        pid: int | None = None
        proc = self._proc
        state_port = state.get("port")
        if proc is not None and proc.poll() is None:
            if state_port is None or state_port == port:
                pid = proc.pid
        elif (
            _is_valid_pid(state.get("pid"))
            and state_port == port
            and _pid_alive(state["pid"])
            and _pid_looks_like_agy_hub(state["pid"], expected_port=port)
        ):
            pid = state["pid"]

        port_open = is_port_open("127.0.0.1", port)
        running = bool(port_open and token and pid is not None)
        agy_bin = find_agy_bin(cfg["agy_bin"], explicit=bool(cfg.get("agy_bin_explicit")))
        return {
            "running": running,
            "port_open": port_open,
            "token_present": bool(token),
            "pid": pid,
            "port": port,
            "agy_bin": agy_bin,
            "agy_version": get_agy_version(agy_bin) if agy_bin else None,
            "workspace_dir": cfg["workspace_dir"],
            "auto_start": cfg["auto_start"],
            "log_path": str(self._log_path(data_dir)),
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            cfg = self._cfg()
            data_dir = self._data_dir(cfg)
            return self._status_unlocked(cfg, data_dir)

    def _stream_pipe(
        self,
        pipe: Any,
        token_path: Path,
        log_path: Path,
        expected_port: int,
        captured_event: threading.Event,
        stop_event: threading.Event,
    ) -> None:
        try:
            while not stop_event.is_set():
                raw_line = pipe.readline(_MAX_PIPE_LINE_BYTES)
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace")
                if not captured_event.is_set() and not stop_event.is_set():
                    match = _TOKEN_RE.search(line)
                    if match and match.group(1) == str(expected_port):
                        _atomic_write_secret(token_path, match.group(2), mode=0o600)
                        captured_event.set()
                try:
                    _append_redacted_log(log_path, line)
                except Exception:
                    pass
        except Exception:
            pass
        finally:
            try:
                pipe.close()
            except Exception:
                pass

    def _signal_pid_or_group(self, pid: int, sig: int) -> None:
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, sig)
            else:
                os.kill(pid, sig)
        except OSError:
            pass

    def _terminate_pid(
        self,
        pid: int,
        expected_port: int | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        if not _pid_alive(pid) or not _pid_looks_like_agy_hub(pid, expected_port=expected_port):
            return
        self._signal_pid_or_group(pid, signal.SIGTERM)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if not _pid_alive(pid):
                return
            time.sleep(0.1)
        if _pid_alive(pid) and _pid_looks_like_agy_hub(pid, expected_port=expected_port):
            self._signal_pid_or_group(pid, signal.SIGKILL)

    def _stop_locked(self, cfg: dict[str, Any], data_dir: Path) -> dict[str, Any]:
        port = int(cfg["hub_port"])
        state = self._read_state(data_dir)
        stopped = False

        if self._pipe_stop_event is not None:
            self._pipe_stop_event.set()
            self._pipe_stop_event = None

        proc = self._proc
        if proc is not None and proc.poll() is None:
            self._terminate_pid(proc.pid, expected_port=port)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            self._proc = None
            stopped = True
        elif _is_valid_pid(state.get("pid")) and _pid_alive(state["pid"]):
            state_port = state.get("port")
            if _pid_looks_like_agy_hub(state["pid"], expected_port=state_port if isinstance(state_port, int) else None):
                self._terminate_pid(state["pid"], expected_port=state_port if isinstance(state_port, int) else None)
                stopped = True

        self._clear_runtime_files(data_dir)
        st = self._status_unlocked(cfg, data_dir)
        st["stopped"] = stopped
        return st

    def _ensure_started_locked(
        self,
        cfg: dict[str, Any],
        data_dir: Path,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        port = int(cfg["hub_port"])
        token_path = self._token_path(data_dir)
        log_path = self._log_path(data_dir)

        current = self._status_unlocked(cfg, data_dir)
        if current["running"]:
            current["token"] = self.read_token()
            return current

        # Clean up stale state or half-alive managed process before spawning.
        self._stop_locked(cfg, data_dir)

        if is_port_open("127.0.0.1", port):
            raise HubManagerError(
                f"Port 127.0.0.1:{port} is already in use without a managed hub token. "
                "Stop the conflicting process or change plugins.entries.hermes-antigravity-bridge.settings.hub_port."
            )

        agy_bin = find_agy_bin(cfg["agy_bin"], explicit=bool(cfg.get("agy_bin_explicit")))
        if not agy_bin:
            raise HubManagerError(
                "Could not locate `agy` binary. Install Antigravity CLI or set a valid `agy_bin` in config.yaml."
            )

        workspace_dir = cfg["workspace_dir"]
        if not Path(workspace_dir).is_dir():
            if cfg.get("workspace_explicit"):
                raise HubManagerError(
                    f"Configured workspace_dir does not exist or is not a directory: {workspace_dir}"
                )
            workspace_dir = str(Path.home())

        cmd = [agy_bin, "--hub", "--hub-port", str(port), "--add-dir", workspace_dir]
        for extra in cfg.get("extra_dirs") or []:
            if Path(extra).is_dir() and not extra.startswith("-"):
                cmd.extend(["--add-dir", extra])

        quoted_cmd = " ".join(shlex.quote(part) for part in cmd)
        _append_redacted_log(
            log_path,
            f"\n[{PLUGIN_ID}] starting: {quoted_cmd} (cwd={shlex.quote(workspace_dir)})\n",
        )
        proc = subprocess.Popen(
            cmd,
            cwd=workspace_dir,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=_sanitized_subprocess_env(),
        )
        self._proc = proc
        self._write_state(
            data_dir,
            {
                "pid": proc.pid,
                "port": port,
                "agy_bin": agy_bin,
                "workspace_dir": workspace_dir,
                "started_at": time.time(),
            },
        )

        captured_event = threading.Event()
        stop_event = threading.Event()
        self._pipe_stop_event = stop_event
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                t = threading.Thread(
                    target=self._stream_pipe,
                    args=(pipe, token_path, log_path, port, captured_event, stop_event),
                    daemon=True,
                )
                t.start()

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            token = self.read_token()
            if is_port_open("127.0.0.1", port) and token:
                st = self._status_unlocked(cfg, data_dir)
                st["token"] = token
                return st
            rc = proc.poll()
            if rc is not None:
                stop_event.set()
                self._pipe_stop_event = None
                self._proc = None
                self._clear_runtime_files(data_dir)
                tail = _tail_file(log_path)
                raise HubManagerError(
                    f"agy --hub exited early with code {rc}" + (f":\n{tail}" if tail else "")
                )
            time.sleep(0.15)

        # Timed out waiting for readiness — clean up process and runtime files.
        stop_event.set()
        self._pipe_stop_event = None
        self._terminate_pid(proc.pid, expected_port=port)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        self._proc = None
        self._clear_runtime_files(data_dir)
        tail = _tail_file(log_path)
        raise HubManagerError(
            f"Timed out after {timeout_s:.0f}s waiting for agy --hub on 127.0.0.1:{port}"
            + (f":\n{tail}" if tail else "")
        )

    def ensure_started(self, timeout_s: float = 30.0) -> dict[str, Any]:
        """Start `agy --hub` if not already listening with a valid managed token."""
        with self._lock:
            cfg = self._cfg()
            data_dir = self._data_dir(cfg)
            with self._file_lock(data_dir):
                return self._ensure_started_locked(cfg, data_dir, timeout_s=timeout_s)

    def stop(self) -> dict[str, Any]:
        """Stop the managed `agy --hub` process if running."""
        with self._lock:
            cfg = self._cfg()
            data_dir = self._data_dir(cfg)
            with self._file_lock(data_dir):
                return self._stop_locked(cfg, data_dir)

    def restart(self, timeout_s: float = 30.0) -> dict[str, Any]:
        """Atomically stop any managed `agy --hub` instance and start a fresh one."""
        with self._lock:
            cfg = self._cfg()
            data_dir = self._data_dir(cfg)
            with self._file_lock(data_dir):
                self._stop_locked(cfg, data_dir)
                return self._ensure_started_locked(cfg, data_dir, timeout_s=timeout_s)
