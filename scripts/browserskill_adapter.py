#!/usr/bin/env python3
"""
Tencent BrowserSkill (bsk) Adapter Module for journal-supp-downloader.

Connects AI agents and journal downloaders to the user's running Chrome or Edge browser
via Tencent/BrowserSkill (https://github.com/Tencent/BrowserSkill).
Reuses existing institutional and publisher login state without remote debugging flags. Verification may still need user interaction.

Key Features:
- Auto-discovery of bsk CLI binary across macOS, Linux, and Windows (supporting BSK_HOME,
  BSK_INSTALL_DIR, ~/.local/bin, ~/.cargo/bin, and system PATH)
- Structured status diagnostics (daemon health, extension connectivity, browser sessions)
- Safe session lifecycle management (with automatic cleanup on error or exit)
- DOM and landing-URL extraction with accordion expansion and get-html fallback
- Visual Object Model inspection ('bsk observe') and interaction ('bsk click')
- User tab borrowing & return ('bsk tab borrow' / 'bsk tab return') for zero-friction handoff
- Bounded small-file transfer and native browser download with atomic file validation
- Seamless persistent session reuse across page fetch and supplementary downloads
- Standalone CLI interface (status, doctor, sessions, tabs, fetch, borrow-fetch, observe, download, stop-all)
"""

import argparse
import atexit
import base64
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import warnings
import zipfile
from urllib.parse import urlparse
from typing import Any, Dict, List, Optional, Tuple


BSK_REPO_DEFAULT = "Tencent/BrowserSkill"
BSK_CHROME_EXTENSION_URL = "https://chromewebstore.google.com/detail/hhcmgoofomhgciiibhipgmgkgnoenaoi"
BSK_EDGE_EXTENSION_URL = "https://microsoftedge.microsoft.com/addons/detail/browserskill/emacgiaaaiojkkpkddmmdfhmokgmnikg"


class BrowserSkillError(Exception):
    """Base exception for BrowserSkill operations."""
    pass


class BrowserSkillUnavailableError(BrowserSkillError):
    """Raised when bsk CLI binary is not installed or not found."""
    pass


class BrowserSkillDaemonError(BrowserSkillError):
    """Raised when BrowserSkill daemon is not running or extension is disconnected."""
    pass


class BrowserSkillSessionError(BrowserSkillError):
    """Raised when starting, operating, or closing a BrowserSkill session fails."""
    pass


class BrowserSkillBindingError(BrowserSkillSessionError):
    """The requested browser or user tab cannot be used; do not substitute another."""


class BrowserSkillExecutionError(BrowserSkillError):
    """Raised when an operation (navigation, evaluate, download, observe) fails inside a session."""
    pass


def find_bsk_executable(install_dir: Optional[str] = None) -> Optional[str]:
    """
    Locates the BrowserSkill (bsk) CLI executable path across macOS, Linux, and Windows.
    Checks:
      0. Explicit install_dir argument (if provided)
      1. BSK_BIN or BSK_PATH environment variables
      2. BSK_INSTALL_DIR environment variable
      3. BSK_HOME environment variable ($BSK_HOME/bin/bsk)
      4. System PATH via shutil.which
      5. Common user installation paths (~/.local/bin, ~/.cargo/bin, ~/.bsk/bin, etc.)
    Returns absolute path or None.
    """
    if install_dir:
        resolved_dir = os.path.abspath(os.path.expanduser(install_dir))
        for fname in ("bsk", "bsk.exe"):
            p = os.path.join(resolved_dir, fname)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return os.path.abspath(p)

    for env_key in ("BSK_BIN", "BSK_PATH"):
        env_val = os.environ.get(env_key)
        if env_val and os.path.isfile(env_val) and os.access(env_val, os.X_OK):
            return os.path.abspath(env_val)

    bsk_install = os.environ.get("BSK_INSTALL_DIR")
    if bsk_install:
        for fname in ("bsk", "bsk.exe"):
            p = os.path.join(bsk_install, fname)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return os.path.abspath(p)

    bsk_home = os.environ.get("BSK_HOME")
    if bsk_home:
        for fname in ("bsk", "bsk.exe"):
            p = os.path.join(bsk_home, "bin", fname)
            if os.path.isfile(p) and os.access(p, os.X_OK):
                return os.path.abspath(p)

    # Standard PATH check
    which_bin = shutil.which("bsk") or shutil.which("bsk.exe")
    if which_bin and os.path.isfile(which_bin) and os.access(which_bin, os.X_OK):
        return os.path.abspath(which_bin)

    # Standard per-platform install locations
    home = os.path.expanduser("~")
    candidates = [
        os.path.join(home, ".local", "bin", "bsk"),
        os.path.join(home, ".local", "bin", "bsk.exe"),
        os.path.join(home, ".cargo", "bin", "bsk"),
        os.path.join(home, ".cargo", "bin", "bsk.exe"),
        os.path.join(home, ".bsk", "bin", "bsk"),
        os.path.join(home, ".bsk", "bin", "bsk.exe"),
        "/usr/local/bin/bsk",
        "/opt/homebrew/bin/bsk",
        os.path.join(home, "bin", "bsk"),
    ]

    if sys.platform.startswith("win"):
        local_app = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        prog_files = os.environ.get("ProgramFiles", "C:\\Program Files")
        user_prof = os.environ.get("USERPROFILE", home)
        candidates.extend([
            os.path.join(user_prof, ".local", "bin", "bsk.exe"),
            os.path.join(local_app, "BrowserSkill", "bsk.exe"),
            os.path.join(local_app, "bsk", "bsk.exe"),
            os.path.join(prog_files, "BrowserSkill", "bsk.exe"),
            os.path.join(user_prof, ".bsk", "bin", "bsk.exe"),
        ])

    for c in candidates:
        if c and os.path.isfile(c) and os.access(c, os.X_OK):
            return os.path.abspath(c)

    return None


def detect_bsk_platform(
    system: Optional[str] = None,
    machine: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Return normalized OS/architecture/release-triple metadata for BrowserSkill installation."""
    env_map = os.environ if env is None else env
    raw_sys = system if system is not None else (platform.system() or sys.platform)
    sys_norm = str(raw_sys).strip().lower()

    if sys_norm == "darwin":
        os_id = "darwin"
    elif sys_norm.startswith("linux"):
        os_id = "linux"
    elif sys_norm in ("windows", "win32") or sys_norm.startswith("win"):
        os_id = "windows"
    else:
        raise BrowserSkillError(
            f"Unsupported OS for BrowserSkill installation: {raw_sys} (macOS, Windows, and Linux supported)"
        )

    if machine is not None:
        raw_arch = machine
    elif os_id == "windows":
        # Prefer WOW64 native architecture env vars on Windows (mirrors install.ps1).
        raw_arch = (
            env_map.get("PROCESSOR_ARCHITEW6432")
            or env_map.get("PROCESSOR_ARCHITECTURE")
            or platform.machine()
        )
    else:
        raw_arch = platform.machine()

    arch_norm = str(raw_arch or "").strip().lower()
    if arch_norm in ("arm64", "aarch64"):
        arch_id = "arm64"
    elif arch_norm in ("x86_64", "amd64", "x64"):
        arch_id = "x64"
    else:
        raise BrowserSkillError(
            f"Unsupported CPU architecture for BrowserSkill on {os_id}: {raw_arch}"
        )

    triple_map = {
        ("darwin", "arm64"): ("aarch64-apple-darwin", "tar.gz", "bsk"),
        ("darwin", "x64"): ("x86_64-apple-darwin", "tar.gz", "bsk"),
        ("linux", "arm64"): ("aarch64-unknown-linux-musl", "tar.gz", "bsk"),
        ("linux", "x64"): ("x86_64-unknown-linux-musl", "tar.gz", "bsk"),
        ("windows", "x64"): ("x86_64-pc-windows-msvc", "zip", "bsk.exe"),
        ("windows", "arm64"): ("aarch64-pc-windows-msvc", "zip", "bsk.exe"),
    }
    triple, archive_ext, binary_name = triple_map[(os_id, arch_id)]
    return {
        "os": os_id,
        "arch": arch_id,
        "platform_key": f"{os_id}-{arch_id}",
        "triple": triple,
        "archive_ext": archive_ext,
        "binary_name": binary_name,
    }


def resolve_bsk_install_dir(
    install_dir: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> str:
    """Resolve the user-local installation directory for the bsk CLI binary."""
    env_map = os.environ if env is None else env
    raw = (install_dir or "").strip() or (env_map.get("BSK_INSTALL_DIR") or "").strip()
    if not raw:
        home = env_map.get("USERPROFILE") if sys.platform.startswith("win") and env_map.get("USERPROFILE") else os.path.expanduser("~")
        raw = os.path.join(home, ".local", "bin")
    return os.path.abspath(os.path.expanduser(raw))


def _prepend_dir_to_process_path(directory: str) -> None:
    """Ensure *directory* is on the current process PATH so subsequent bsk calls resolve cleanly."""
    if not directory:
        return
    current = os.environ.get("PATH", "")
    parts = [p for p in current.split(os.pathsep) if p]
    norm_target = os.path.normcase(os.path.abspath(directory))
    if any(os.path.normcase(os.path.abspath(p)) == norm_target for p in parts):
        return
    os.environ["PATH"] = directory + (os.pathsep + current if current else "")


def _bsk_http_get_bytes(url: str, timeout: float = 30.0) -> bytes:
    """Download *url* via urllib with explicit timeout and user-agent."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "journal-supp-downloader-bsk-setup/1.0"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _probe_bsk_version(bsk_bin: str, timeout: float = 4.0) -> Optional[str]:
    """Run ``bsk --version`` and return version string on success, else None."""
    try:
        res = subprocess.run(
            [bsk_bin, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if res.returncode == 0:
            return (res.stdout or res.stderr).strip() or "unknown"
    except Exception:
        pass
    return None


def _run_official_bsk_installer(
    platform_info: Dict[str, str],
    install_dir: str,
    *,
    repo: str = BSK_REPO_DEFAULT,
    version: Optional[str] = None,
    timeout: float = 120.0,
) -> Tuple[bool, str]:
    """Run Tencent/BrowserSkill's official install.sh (macOS/Linux) or install.ps1 (Windows)."""
    proc_env = os.environ.copy()
    proc_env["BSK_REPO"] = repo
    proc_env["BSK_INSTALL_DIR"] = install_dir
    if version:
        proc_env["BSK_VERSION"] = version.lstrip("v")

    os_id = platform_info["os"]
    with tempfile.TemporaryDirectory(prefix="bsk-installer-") as tmp_dir:
        if os_id in ("darwin", "linux"):
            sh_bin = shutil.which("sh") or "/bin/sh"
            if not os.path.exists(sh_bin) and not shutil.which("sh"):
                return False, "POSIX shell 'sh' not found"
            script_url = f"https://raw.githubusercontent.com/{repo}/main/install.sh"
            script_path = os.path.join(tmp_dir, "install.sh")
            try:
                script_bytes = _bsk_http_get_bytes(script_url, timeout=min(timeout, 30.0))
                with open(script_path, "wb") as f:
                    f.write(script_bytes)
            except Exception as exc:
                return False, f"Failed to download install.sh: {exc}"
            try:
                res = subprocess.run(
                    [sh_bin, script_path],
                    env=proc_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=timeout,
                )
            except Exception as exc:
                return False, f"Failed executing install.sh: {exc}"
            output = (res.stdout or "").strip()
            if res.returncode != 0:
                return False, f"install.sh exited with {res.returncode}: {output}"
            return True, output

        # Windows PowerShell path
        ps_bin = (
            shutil.which("pwsh")
            or shutil.which("powershell")
            or shutil.which("powershell.exe")
        )
        if not ps_bin:
            sys_root = proc_env.get("SystemRoot", r"C:\Windows")
            candidate_ps = os.path.join(sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
            if os.path.isfile(candidate_ps):
                ps_bin = candidate_ps
        if not ps_bin:
            return False, "PowerShell executable not found on Windows"

        script_url = f"https://raw.githubusercontent.com/{repo}/main/install.ps1"
        script_path = os.path.join(tmp_dir, "install.ps1")
        try:
            script_bytes = _bsk_http_get_bytes(script_url, timeout=min(timeout, 30.0))
            with open(script_path, "wb") as f:
                f.write(script_bytes)
            cmd = [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", script_path]
        except Exception as exc:
            # Fallback to PowerShell TLS 1.2 web fetch in case Python SSL store lacks corporate/root certs.
            ps_inline = (
                "[Net.ServicePointManager]::SecurityProtocol = "
                "[Net.SecurityProtocolType]::Tls12 -bor [Net.ServicePointManager]::SecurityProtocol; "
                f"irm '{script_url}' | iex"
            )
            cmd = [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_inline]

        try:
            res = subprocess.run(
                cmd,
                env=proc_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
            )
        except Exception as exc:
            return False, f"Failed executing install.ps1: {exc}"
        output = (res.stdout or "").strip()
        if res.returncode != 0:
            return False, f"install.ps1 exited with {res.returncode}: {output}"
        return True, output


def _install_bsk_via_release_archive(
    platform_info: Dict[str, str],
    install_dir: str,
    *,
    repo: str = BSK_REPO_DEFAULT,
    version: Optional[str] = None,
    timeout: float = 120.0,
) -> str:
    """Cross-platform pure-Python installer downloading and verifying GitHub Release assets."""
    github_base = f"https://github.com/{repo}"
    clean_version = version.lstrip("v") if version else None

    manifest: Optional[Dict[str, Any]] = None
    if clean_version:
        tag = f"cli-v{clean_version}"
        manifest_url = f"{github_base}/releases/download/{tag}/version.json"
        try:
            manifest = json.loads(_bsk_http_get_bytes(manifest_url, timeout=min(timeout, 25.0)).decode("utf-8"))
        except Exception:
            manifest = None
    else:
        manifest_url = f"{github_base}/releases/latest/download/version.json"
        try:
            manifest = json.loads(_bsk_http_get_bytes(manifest_url, timeout=min(timeout, 25.0)).decode("utf-8"))
        except Exception as exc:
            raise BrowserSkillError(f"Could not fetch BrowserSkill version.json from {manifest_url}: {exc}") from exc
        clean_version = str((manifest or {}).get("version") or "").strip().lstrip("v")
        if not clean_version:
            raise BrowserSkillError("Could not parse BrowserSkill version from version.json")
        tag = f"cli-v{clean_version}"

    platform_key = platform_info["platform_key"]
    assets = manifest.get("assets") if isinstance(manifest, dict) else None
    asset = assets.get(platform_key) if isinstance(assets, dict) else None
    if platform_info["os"] == "windows" and platform_info["arch"] == "arm64" and not asset:
        raise BrowserSkillError(f"version.json does not list a Windows ARM64 package for bsk {clean_version}")

    expected_sha = str(asset.get("sha256") or "").strip().lower() if isinstance(asset, dict) else ""
    archive_name = f"bsk-v{clean_version}-{platform_info['triple']}.{platform_info['archive_ext']}"
    download_url = f"{github_base}/releases/download/{tag}/{archive_name}"

    with tempfile.TemporaryDirectory(prefix="bsk-py-install-") as tmp_dir:
        archive_path = os.path.join(tmp_dir, archive_name)
        try:
            archive_bytes = _bsk_http_get_bytes(download_url, timeout=timeout)
        except Exception as exc:
            raise BrowserSkillError(f"Failed downloading {download_url}: {exc}") from exc

        if expected_sha:
            actual_sha = hashlib.sha256(archive_bytes).hexdigest().lower()
            if actual_sha != expected_sha:
                raise BrowserSkillError(
                    f"Checksum mismatch for {archive_name}: expected {expected_sha}, got {actual_sha}"
                )

        with open(archive_path, "wb") as f:
            f.write(archive_bytes)

        binary_name = platform_info["binary_name"]
        extracted_bytes: Optional[bytes] = None
        if platform_info["archive_ext"] == "tar.gz":
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if member.isfile() and os.path.basename(member.name) == binary_name:
                        f_obj = tf.extractfile(member)
                        if f_obj is not None:
                            extracted_bytes = f_obj.read()
                            break
        else:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    if not info.is_dir() and os.path.basename(info.filename) == binary_name:
                        extracted_bytes = zf.read(info.filename)
                        break

        if not extracted_bytes:
            raise BrowserSkillError(f"{binary_name} not found inside downloaded archive {archive_name}")

        os.makedirs(install_dir, exist_ok=True)
        target_path = os.path.join(install_dir, binary_name)
        staged_path = os.path.join(install_dir, f".{binary_name}.install-{uuid.uuid4().hex}")
        try:
            with open(staged_path, "wb") as f:
                f.write(extracted_bytes)
            if platform_info["os"] != "windows":
                os.chmod(staged_path, 0o755)
            elif os.path.exists(target_path):
                # Mirror install.ps1: stop running daemon before replacing bsk.exe on Windows.
                stop_res = subprocess.run(
                    [staged_path, "daemon", "stop"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15.0,
                )
                if stop_res.returncode != 0:
                    raise BrowserSkillError(
                        "Could not stop running bsk daemon on Windows before replacing bsk.exe; "
                        "stop any active bsk daemon and retry."
                    )
            os.replace(staged_path, target_path)
            if platform_info["os"] != "windows":
                os.chmod(target_path, 0o755)
            return target_path
        except Exception:
            if os.path.exists(staged_path):
                try:
                    os.remove(staged_path)
                except OSError:
                    pass
            raise


def _run_bsk_doctor(bsk_bin: str, timeout: float = 10.0) -> Tuple[Optional[bool], str]:
    """Run ``bsk doctor`` capturing combined output without leaking raw stdout."""
    try:
        res = subprocess.run(
            [bsk_bin, "doctor"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
        return (res.returncode == 0), (res.stdout or "").strip()
    except Exception as exc:
        return None, str(exc)


def install_browserskill(
    *,
    install_dir: Optional[str] = None,
    version: Optional[str] = None,
    repo: str = BSK_REPO_DEFAULT,
    force: bool = False,
    check_only: bool = False,
    run_doctor: bool = True,
    timeout: float = 120.0,
) -> Dict[str, Any]:
    """
    Ensure the BrowserSkill (bsk) CLI dependency is installed for Windows or macOS (and Linux).

    - Checks if ``bsk`` is already installed and responsive (idempotent unless *force* or *version* is set).
    - If missing (and not *check_only*), tries Tencent/BrowserSkill's official installer
      (``install.ps1`` on Windows, ``install.sh`` on macOS/Linux) and falls back to verified
      pure-Python GitHub Release extraction with SHA-256 checksum validation.
    - Runs ``bsk --version``, ``check_browserskill_status``, and optional ``bsk doctor`` to report
      whether the Chrome/Edge browser extension is connected or needs manual browser installation.
    """
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", repo or ""):
        raise BrowserSkillError(f"Invalid GitHub repository specification: {repo!r}")

    platform_info = detect_bsk_platform()
    target_install_dir = resolve_bsk_install_dir(install_dir)
    extension_urls = {
        "chrome": BSK_CHROME_EXTENSION_URL,
        "edge": BSK_EDGE_EXTENSION_URL,
    }

    existing_exe = find_bsk_executable(install_dir=install_dir)
    existing_ver = _probe_bsk_version(existing_exe) if existing_exe else None

    already_installed = False
    installed_now = False
    method = None
    installer_notes: List[str] = []
    exe: Optional[str] = None
    version_str: Optional[str] = None

    if existing_exe and existing_ver and not force and not version:
        exe = existing_exe
        version_str = existing_ver
        already_installed = True
        method = "existing"
    elif check_only:
        return {
            "installed": False,
            "already_installed": False,
            "installed_now": False,
            "method": None,
            "platform": platform_info,
            "install_dir": target_install_dir,
            "bsk_path": existing_exe,
            "version": existing_ver,
            "daemon_running": False,
            "browser_connected": False,
            "ready": False,
            "doctor_ok": None,
            "doctor_output": None,
            "extension_urls": extension_urls,
            "notes": [],
            "message": (
                "BrowserSkill (bsk) CLI is not installed yet. "
                "Run 'python scripts/browserskill_adapter.py install' to install it."
            ),
        }
    else:
        ok, installer_msg = _run_official_bsk_installer(
            platform_info,
            target_install_dir,
            repo=repo,
            version=version,
            timeout=timeout,
        )
        if ok:
            method = "official_installer"
            if installer_msg:
                installer_notes.append(installer_msg)
            exe = find_bsk_executable(install_dir=target_install_dir)
            version_str = _probe_bsk_version(exe) if exe else None

        if not ok or not exe or not version_str:
            if not ok and installer_msg:
                installer_notes.append(f"Official installer fallback: {installer_msg}")
            exe = _install_bsk_via_release_archive(
                platform_info,
                target_install_dir,
                repo=repo,
                version=version,
                timeout=timeout,
            )
            method = "python_release_fallback"
            version_str = _probe_bsk_version(exe)
            if not version_str:
                raise BrowserSkillError(f"Installed bsk binary at {exe} failed '--version' check")

        installed_now = True

    _prepend_dir_to_process_path(os.path.dirname(exe))
    status_info = check_browserskill_status(bsk_bin=exe, timeout=8.0)
    doctor_ok, doctor_output = _run_bsk_doctor(exe) if run_doctor else (None, None)

    ready = bool(status_info.get("ready"))
    if ready:
        msg = f"BrowserSkill CLI ({version_str}) and browser extension are ready."
    else:
        msg = (
            f"BrowserSkill CLI ({version_str}) is installed at {exe}, "
            f"but browser extension is not connected yet ({status_info.get('message')}). "
            f"Install/enable the extension in Chrome ({BSK_CHROME_EXTENSION_URL}) or Edge ({BSK_EDGE_EXTENSION_URL})."
        )

    return {
        "installed": True,
        "already_installed": already_installed,
        "installed_now": installed_now,
        "method": method,
        "platform": platform_info,
        "install_dir": target_install_dir,
        "bsk_path": exe,
        "version": version_str,
        "daemon_running": bool(status_info.get("daemon_running")),
        "browser_connected": bool(status_info.get("browser_connected")),
        "browsers": status_info.get("browsers", []),
        "ready": ready,
        "doctor_ok": doctor_ok,
        "doctor_output": doctor_output,
        "extension_urls": extension_urls,
        "notes": installer_notes,
        "message": msg,
    }


def is_browserskill_available(timeout: float = 2.0) -> bool:
    """
    Checks if BrowserSkill (bsk) CLI is installed and responsive.
    Runs 'bsk --version' with a short timeout.
    """
    exe = find_bsk_executable()
    if not exe:
        return False
    try:
        res = subprocess.run(
            [exe, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        return res.returncode == 0
    except Exception:
        return False


def _parse_json_safely(raw_text: str) -> Optional[Any]:
    """
    Attempts to parse JSON from text safely without catastrophic regex backtracking.
    Handles exact JSON, JSON wrapped in terminal logs, and JSON Lines output streams.
    """
    if not raw_text or not raw_text.strip():
        return None
    text = raw_text.strip()
    try:
        return json.loads(text)
    except Exception:
        pass

    # Try finding outermost {...} using index bounds (safe O(N) scan)
    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidate = text[first_brace : last_brace + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # Try finding outermost [...] using index bounds
    first_bracket = text.find("[")
    last_bracket = text.rfind("]")
    if first_bracket != -1 and last_bracket > first_bracket:
        candidate = text[first_bracket : last_bracket + 1]
        try:
            return json.loads(candidate)
        except Exception:
            pass

    # Try parsing line-by-line from bottom (common in bsk JSON Lines stream)
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    for line in reversed(lines[-50:]):
        if (line.startswith("{") and line.endswith("}")) or (line.startswith("[") and line.endswith("]")):
            try:
                return json.loads(line)
            except Exception:
                continue

    return None


def check_browserskill_status(
    bsk_bin: Optional[str] = None, timeout: float = 8.0
) -> Dict[str, Any]:
    """
    Queries BrowserSkill daemon and extension status via 'bsk status'.
    Returns structured status dict:
      - available: bool
      - bsk_path: Optional[str]
      - version: Optional[str]
      - daemon_running: bool
      - browser_connected: bool
      - browsers: List[Any]
      - message: str
      - raw: Any
    """
    exe = bsk_bin or find_bsk_executable()
    if not exe:
        return {
            "available": False,
            "ready": False,
            "bsk_path": None,
            "version": None,
            "daemon_running": False,
            "browser_connected": False,
            "browsers": [],
            "message": (
                "BrowserSkill (bsk) executable not found. "
                "Run 'python scripts/browserskill_adapter.py install' or install via: https://github.com/Tencent/BrowserSkill"
            ),
            "raw": None,
        }

    version_str = None
    try:
        v_res = subprocess.run(
            [exe, "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        if v_res.returncode == 0:
            version_str = v_res.stdout.strip()
    except Exception:
        pass

    try:
        s_res = subprocess.run(
            [exe, "status", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
        )
        raw_out = s_res.stdout
        parsed = _parse_json_safely(raw_out)

        daemon_running = False
        browser_connected = False
        browsers = []

        if isinstance(parsed, dict) and s_res.returncode == 0:
            # Current CLI returns StatusResult directly (daemon_version, pid, browsers).
            daemon_val = parsed.get("daemon", parsed.get("daemon_running"))
            if isinstance(daemon_val, dict):
                daemon_running = daemon_val.get("running") is True or daemon_val.get("ok") is True
            elif isinstance(daemon_val, bool):
                daemon_running = daemon_val
            else:
                daemon_running = bool(parsed.get("daemon_version")) or parsed.get("ok") is True or parsed.get("status") in ("ok", "ready", "running")
            raw_browsers = parsed.get("browsers", parsed.get("connected_browsers", []))
            browsers = raw_browsers if isinstance(raw_browsers, list) else []
            browser_connected = daemon_running and (
                any(not isinstance(b, dict) or b.get("connected", True) is not False for b in browsers)
                or parsed.get("browser_connected") is True
                or parsed.get("extension_connected") is True
            )
        # Unknown text formats are not evidence of readiness: "disconnected"
        # and "not running" used to be incorrectly classified as healthy.

        msg = "BrowserSkill is ready." if (daemon_running and browser_connected) else (
            "Daemon is running, but no browser extension connected." if daemon_running else (
                "BrowserSkill daemon is stopped. Run 'bsk daemon start' to start it."
            )
        )

        return {
            "available": True,
            "bsk_path": exe,
            "version": version_str,
            "daemon_running": daemon_running,
            "browser_connected": browser_connected,
            "browsers": browsers,
            "message": msg,
            "ready": daemon_running and browser_connected,
            "protocol_version": parsed.get("protocol_version") if isinstance(parsed, dict) else None,
            "version_skew_browsers": parsed.get("version_skew_browsers", []) if isinstance(parsed, dict) else [],
            "raw": parsed or raw_out,
        }
    except Exception as e:
        return {
            "available": True,
            "bsk_path": exe,
            "version": version_str,
            "daemon_running": False,
            "browser_connected": False,
            "browsers": [],
            "ready": False,
            "message": f"Failed to query BrowserSkill daemon status: {e}",
            "raw": None,
        }


class BrowserSkillSession:
    """
    Context manager for an isolated BrowserSkill agent session.
    Manages 'bsk session start' and guarantees 'bsk session stop' on exit.
    Supports navigation, native 'bsk get-html', JavaScript evaluate,
    'bsk observe', 'bsk click', user tab borrowing/returning, and authenticated file downloads.
    """

    def __init__(
        self,
        browser: Optional[str] = None,
        no_focus: bool = True,
        bsk_bin: Optional[str] = None,
        timeout: float = 45.0,
    ):
        self.browser = browser
        self.no_focus = no_focus
        self.bsk_bin = bsk_bin or find_bsk_executable()
        self.timeout = timeout
        self.session_id: Optional[str] = None
        self.borrowed_tabs = set()
        self.tab_id: Optional[str] = None
        self.current_url: Optional[str] = None

        if not self.bsk_bin:
            raise BrowserSkillUnavailableError(
                "BrowserSkill CLI (bsk) is not installed or not found in PATH. "
                "Run 'python scripts/browserskill_adapter.py install' first."
            )

    def start(self) -> str:
        """
        Starts a new isolated Agent Window session and returns the session_id.
        """
        if self.session_id:
            return self.session_id

        cmd = [self.bsk_bin, "session", "start", "--json"]
        if self.no_focus:
            cmd.append("--no-focus")
        if self.browser:
            cmd.extend(["--browser", str(self.browser)])

        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=self.timeout,
            )
        except Exception as e:
            raise BrowserSkillSessionError(f"Failed to execute 'bsk session start': {e}") from e

        if res.returncode != 0:
            err_msg = res.stderr.strip() or res.stdout.strip() or f"exit code {res.returncode}"
            raise BrowserSkillSessionError(f"BrowserSkill failed to start session: {err_msg}")

        parsed = _parse_json_safely(res.stdout)
        if isinstance(parsed, dict) and parsed.get("ok") is False:
            raise BrowserSkillSessionError(f"Session start failed: {parsed.get('error')}")
        sid = None
        if isinstance(parsed, dict):
            sid = (
                parsed.get("session_id")
                or parsed.get("sessionId")
                or parsed.get("id")
            )
            if not sid and "reply" in parsed and isinstance(parsed["reply"], dict):
                sid = parsed["reply"].get("session_id") or parsed["reply"].get("sessionId")
            if not sid and "data" in parsed and isinstance(parsed["data"], dict):
                sid = parsed["data"].get("session_id") or parsed["data"].get("sessionId")

        if not sid:
            # Fallback regex search on stdout:
            # Matches "session_id: abc", "session: abc", "session started: abc", "started session abc"
            patterns = [
                r'(?:session[_-]?id|session\s+id|session\s+started|session)\s*[:=]\s*["\']?([A-Za-z0-9_-]+)',
                r'(?:session\s+started|started\s+session)\s+["\']?([A-Za-z0-9_-]+)',
            ]
            for pat in patterns:
                m = re.search(pat, res.stdout, re.IGNORECASE)
                if m:
                    sid = m.group(1)
                    break

        if not sid:
            raise BrowserSkillSessionError(
                f"Could not extract session_id from BrowserSkill response: {res.stdout.strip()}"
            )

        self.session_id = str(sid)
        atexit.register(self.stop)
        return self.session_id

    def stop(self) -> bool:
        """
        Stops the active session and releases browser tabs. Suppresses errors to prevent masking.
        """
        if not self.session_id:
            return True
        sid = self.session_id
        # Return borrowed tabs even if stopping the session later fails.
        for tab_id in list(self.borrowed_tabs):
            self.tab_return(tab_id)
        try:
            res = subprocess.run(
                [self.bsk_bin, "session", "stop", sid],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, timeout=15.0,
            )
            if res.returncode == 0:
                self.session_id = None
                self.tab_id = None
                self.current_url = None
                self.borrowed_tabs.clear()
                atexit.unregister(self.stop)
                return True
        except Exception:
            pass
        warnings.warn(f"BrowserSkill session {sid} could not be stopped; run bsk session stop {sid}.", RuntimeWarning)
        return False

    def _target_args(self):
        return ["--tab-id", self.tab_id] if self.tab_id else []

    def __enter__(self) -> "BrowserSkillSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.stop()

    def navigate(self, url: str, timeout: Optional[float] = None) -> bool:
        """
        Navigates the active session tab to target URL.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or self.timeout
        cmd = [self.bsk_bin, "navigate", url, "--session", self.session_id] + self._target_args()
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res.returncode != 0:
                err_msg = res.stderr.strip() or res.stdout.strip()
                raise BrowserSkillExecutionError(f"Navigation to {url} failed: {err_msg}")
            self.current_url = url
            return True
        except subprocess.TimeoutExpired:
            raise BrowserSkillExecutionError(f"Navigation to {url} timed out after {to}s.")
        except Exception as e:
            if isinstance(e, BrowserSkillExecutionError):
                raise
            raise BrowserSkillExecutionError(f"Navigation error: {e}") from e

    def get_html(self, out_path: Optional[str] = None, timeout: Optional[float] = None) -> str:
        """
        Retrieves page HTML using the native 'bsk get-html' command.
        Falls back to evaluate("document.documentElement.outerHTML") if get-html is unavailable.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 30.0

        # Try native bsk get-html
        cmd = [self.bsk_bin, "get-html", "--session", self.session_id, "--json"] + self._target_args()
        if out_path:
            cmd.extend(["--out", out_path])

        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res.returncode == 0:
                parsed = _parse_json_safely(res.stdout)
                content = parsed.get("html") if isinstance(parsed, dict) and not parsed.get("truncated") else None
                if isinstance(content, str) and content.strip():
                    return content
                if parsed is None and res.stdout.lstrip().startswith("<"):
                    return res.stdout
        except Exception:
            pass

        # Fallback to evaluate document.documentElement.outerHTML
        try:
            html = self.evaluate("document.documentElement.outerHTML", timeout=to)
            if not isinstance(html, str) or not html.strip():
                raise BrowserSkillExecutionError("Empty HTML result")
            if out_path and html:
                with open(out_path, "w", encoding="utf-8") as f:
                    f.write(html)
            return html
        except Exception as e:
            raise BrowserSkillExecutionError(f"Failed to extract HTML DOM: {e}") from e

    def observe(self, timeout: Optional[float] = None) -> Any:
        """
        Runs 'bsk observe --session <id> --json' to inspect the Visual Object Model / interactive element references (@e1, @e2, etc.).
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 15.0
        cmd = [self.bsk_bin, "observe", "--session", self.session_id, "--json"] + self._target_args()
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res.returncode == 0:
                parsed = _parse_json_safely(res.stdout)
                return parsed if parsed is not None else res.stdout.strip()
            # Try without --json
            res2 = subprocess.run(
                [self.bsk_bin, "observe", "--session", self.session_id] + self._target_args(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res2.returncode == 0:
                return res2.stdout.strip()
            err_msg = res.stderr.strip() or res.stdout.strip()
            raise BrowserSkillExecutionError(f"Observe failed: {err_msg}")
        except subprocess.TimeoutExpired:
            raise BrowserSkillExecutionError(f"Observe timed out after {to}s.")
        except Exception as e:
            if isinstance(e, BrowserSkillExecutionError):
                raise
            raise BrowserSkillExecutionError(f"Observe error: {e}") from e

    def click(self, ref: str, timeout: Optional[float] = None) -> bool:
        """
        Runs 'bsk click <ref> --session <id>' to click an element reference.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 15.0
        cmd = [self.bsk_bin, "click", ref, "--session", self.session_id] + self._target_args()
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res.returncode != 0:
                err = res.stderr.strip() or res.stdout.strip()
                raise BrowserSkillExecutionError(f"Click on {ref} failed: {err}")
            return True
        except subprocess.TimeoutExpired:
            raise BrowserSkillExecutionError(f"Click on {ref} timed out after {to}s.")
        except Exception as e:
            if isinstance(e, BrowserSkillExecutionError):
                raise
            raise BrowserSkillExecutionError(f"Click error: {e}") from e

    def evaluate(self, script: str, timeout: Optional[float] = None) -> Any:
        """
        Executes JavaScript snippet in the target session tab and returns parsed result.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 15.0
        cmd = [self.bsk_bin, "evaluate", script, "--session", self.session_id, "--json"] + self._target_args()
        try:
            res = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=to,
            )
            if res.returncode != 0:
                raise BrowserSkillExecutionError(f"Evaluate failed: {res.stderr.strip() or res.stdout.strip()}")

            parsed = _parse_json_safely(res.stdout)
            if isinstance(parsed, dict):
                if parsed.get("ok") is False:
                    raise BrowserSkillExecutionError(f"JavaScript evaluation failed: {parsed.get('error')}")
                # Check for .ok status or .result field
                if "result" in parsed:
                    return parsed["result"]
                if "value" in parsed:
                    return parsed["value"]
                if "data" in parsed:
                    return parsed["data"]
                return parsed
            elif parsed is not None:
                return parsed

            return res.stdout.strip()
        except subprocess.TimeoutExpired:
            raise BrowserSkillExecutionError(f"JavaScript evaluation timed out after {to}s.")
        except Exception as e:
            if isinstance(e, BrowserSkillExecutionError):
                raise
            raise BrowserSkillExecutionError(f"Evaluate error: {e}") from e

    def tab_list(self, scope: Optional[str] = None, timeout: Optional[float] = None) -> List[Dict[str, Any]]:
        """
        Lists tabs in current session or user browser tabs.
        scope can be 'user' to list user tabs available for borrowing.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 10.0
        cmd = [self.bsk_bin, "tab", "list", "--session", self.session_id, "--json"]
        if scope:
            cmd.extend(["--scope", scope])
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=to)
            parsed = _parse_json_safely(res.stdout)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict) and "tabs" in parsed and isinstance(parsed["tabs"], list):
                return parsed["tabs"]
            return []
        except Exception:
            return []

    def tab_borrow(self, tab_id: str, timeout: Optional[float] = None) -> bool:
        """
        Borrows a user tab into the active agent session context.
        """
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        if str(tab_id) in self.borrowed_tabs:
            self.tab_id = str(tab_id)
            return True
        to = timeout or 30.0
        cmd = [self.bsk_bin, "tab", "borrow", str(tab_id), "--session", self.session_id]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=to)
            if res.returncode != 0:
                err = res.stderr.strip() or res.stdout.strip()
                raise BrowserSkillExecutionError(f"Tab borrow failed for tab {tab_id}: {err}")
            self.borrowed_tabs.add(str(tab_id))
            self.tab_id = str(tab_id)
            return True
        except subprocess.TimeoutExpired:
            raise BrowserSkillExecutionError(f"Tab borrow timed out for tab {tab_id}.")
        except Exception as e:
            if isinstance(e, BrowserSkillExecutionError):
                raise
            raise BrowserSkillExecutionError(f"Tab borrow error: {e}") from e

    def tab_return(self, tab_id: str, timeout: Optional[float] = None) -> bool:
        """
        Returns a borrowed user tab back to its original window context.
        """
        if not self.session_id:
            return False
        to = timeout or 15.0
        cmd = [self.bsk_bin, "tab", "return", str(tab_id), "--session", self.session_id]
        try:
            res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=to)
            if res.returncode == 0:
                self.borrowed_tabs.discard(str(tab_id))
                if self.tab_id == str(tab_id):
                    self.tab_id = None
                return True
            return False
        except Exception:
            return False

    def download_url_in_session(self, url: str, out_path: str, timeout: Optional[float] = None) -> str:
        """Bounded in-page transfer for small files; native download handles larger files."""
        limit = 8 * 1024 * 1024
        to = timeout or 30.0
        script = f"""
        (async () => {{
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), {max(1, int(to * 1000))});
            try {{
                const resp = await fetch({json.dumps(url)}, {{credentials: 'include', signal: controller.signal}});
                if (!resp.ok) throw new Error('HTTP ' + resp.status);
                if (Number(resp.headers.get('content-length')) > {limit}) throw new Error('Native download required: file too large');
                const reader = resp.body.getReader();
                const chunks = [];
                let size = 0;
                while (true) {{
                    const part = await reader.read();
                    if (part.done) break;
                    size += part.value.byteLength;
                    if (size > {limit}) {{ await reader.cancel(); throw new Error('Native download required: file too large'); }}
                    chunks.push(part.value);
                }}
                const blob = new Blob(chunks);
                const base64 = await new Promise((resolve, reject) => {{
                    const reader = new FileReader();
                    reader.onload = () => resolve(reader.result.split(',')[1]);
                    reader.onerror = () => reject(new Error('FileReader failed'));
                    reader.readAsDataURL(blob);
                }});
                return {{ok: true, base64, size}};
            }} finally {{ clearTimeout(timer); controller.abort(); }}
        }})()
        """
        result = self.evaluate(script, timeout=to + 2)
        if isinstance(result, str):
            result = _parse_json_safely(result)
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise BrowserSkillExecutionError("In-page download failed")
        encoded = result.get("base64", "")
        if not isinstance(encoded, str) or len(encoded) > ((limit + 2) // 3) * 4:
            raise BrowserSkillExecutionError("In-page download exceeds transfer limit")
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > limit or result.get("size") != len(data):
            raise BrowserSkillExecutionError("Incomplete in-page download")
        with open(out_path, "wb") as stream:
            stream.write(data)
        return out_path

    def download(self, target: str, out_path: str, overwrite: bool = True,
                 timeout: Optional[float] = None) -> str:
        """Stage downloads atomically; URLs are converted to actual DOM link targets."""
        if not self.session_id:
            raise BrowserSkillSessionError("Session is not active.")
        to = timeout or 60.0
        out_abs = os.path.abspath(out_path)
        if os.path.exists(out_abs) and not overwrite:
            raise FileExistsError(out_abs)
        os.makedirs(os.path.dirname(out_abs), exist_ok=True)
        anchor_id = None
        with tempfile.TemporaryDirectory(prefix=".bsk-", dir=os.path.dirname(out_abs)) as staging:
            staged = os.path.join(staging, os.path.basename(out_abs))
            is_url = target.startswith(("http://", "https://"))
            transferred = False
            if is_url:
                try:
                    self.download_url_in_session(target, staged, timeout=min(to, 30.0))
                    from supp_finder import validate_downloaded_file
                    transferred, _ = validate_downloaded_file(staged)
                    if not transferred and os.path.exists(staged):
                        os.remove(staged)
                except Exception:
                    if os.path.exists(staged):
                        os.remove(staged)
            try:
                if not transferred:
                    native_target = target
                    if is_url:
                        # bsk download takes refs/selectors, never a URL. A temporary
                        # anchor lets the browser handle cross-origin/native transfers.
                        anchor_id = "journal-bsk-" + uuid.uuid4().hex
                        self.evaluate(f"""(() => {{
                            const a = document.createElement('a');
                            a.id = {json.dumps(anchor_id)};
                            a.href = {json.dumps(target)};
                            a.download = '';
                            a.textContent = 'Download supplementary file';
                            document.body.appendChild(a);
                            return true;
                        }})()""", timeout=min(to, 10.0))
                        native_target = "#" + anchor_id
                    cmd = [self.bsk_bin, "download", native_target, "--session", self.session_id,
                           "--out", staged, "--json", "--timeout", f"{max(1, int(to * 1000))}ms"] + self._target_args()
                    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                            text=True, timeout=to + 5)
                    operation = None
                    deadline = time.monotonic() + to
                    while True:
                        payload = _parse_json_safely(result.stdout) or {}
                        data = payload.get("data") or payload.get("error", {}).get("data") or payload
                        if isinstance(payload.get("result"), dict) and "state" in payload["result"]:
                            data = payload["result"]
                        if result.returncode == 6:
                            dialog = data.get("dialog") or {}
                            operation = data.get("operation_id") or payload.get("operation_id") or operation
                            kind = dialog.get("type") or dialog.get("kind")
                            dialog_id = dialog.get("id") or dialog.get("dialog_id")
                            message = str(dialog.get("message") or "")
                            safe_confirm = bool(re.search(r"\bdownload\b|下载", message, re.I)) and not re.search(
                                r"\b(?:delete|remove|edit|upload|publish|submit|purchase|pay)\b|删除|移除|编辑|上传|发布|支付|购买", message, re.I)
                            if not operation or not dialog_id or (kind != "alert" and not (kind == "confirm" and safe_confirm)):
                                raise BrowserSkillExecutionError("Download dialog needs an explicit decision; it was not automatically accepted")
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise BrowserSkillExecutionError("Timed out waiting for suspended download")
                            decision = subprocess.run([self.bsk_bin, "dialog", "accept", str(dialog_id), "--session", self.session_id, "--json"],
                                                      capture_output=True, text=True, timeout=remaining)
                            if decision.returncode:
                                raise BrowserSkillExecutionError("Could not resolve download dialog")
                        elif operation and result.returncode == 0:
                            state = data.get("state")
                            if state == "completed":
                                if not isinstance(data.get("result"), dict) or data["result"].get("saved") is not True:
                                    raise BrowserSkillExecutionError("Completed download was not saved")
                                break
                            if state == "failed":
                                raise BrowserSkillExecutionError(f"Suspended download failed: {data.get('error')}")
                            if state != "running":
                                raise BrowserSkillExecutionError("Unknown suspended download state")
                            time.sleep(min(0.2, max(0, deadline - time.monotonic())))
                        else:
                            break
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise BrowserSkillExecutionError("Timed out waiting for suspended download")
                        result = subprocess.run([self.bsk_bin, "operation", "await", str(operation), "--session", self.session_id,
                                                 "--out", staged, "--json"], capture_output=True, text=True, timeout=remaining)
                    if result.returncode != 0:
                        raise BrowserSkillExecutionError(f"Native download failed: {result.stderr.strip() or result.stdout.strip()}")
                if not os.path.isfile(staged) or os.path.getsize(staged) == 0:
                    raise BrowserSkillExecutionError("BrowserSkill reported success without a nonempty file")
                if overwrite:
                    os.replace(staged, out_abs)
                else:
                    # Exclusive creation also protects against a concurrent writer.
                    with open(staged, "rb") as source, open(out_abs, "xb") as destination:
                        shutil.copyfileobj(source, destination)
                return out_abs
            finally:
                if anchor_id:
                    try:
                        self.evaluate(f"document.getElementById({json.dumps(anchor_id)})?.remove()", timeout=5.0)
                    except Exception:
                        pass

    @classmethod
    def stop_all(cls, bsk_bin: Optional[str] = None) -> bool:
        """Emergency cleanup to terminate all active sessions."""
        exe = bsk_bin or find_bsk_executable()
        if not exe:
            return False
        try:
            res = subprocess.run(
                [exe, "session", "stop", "--all"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10.0,
            )
            return res.returncode == 0
        except Exception:
            return False

    @classmethod
    def list_sessions(cls, bsk_bin: Optional[str] = None, timeout: float = 5.0) -> List[Dict[str, Any]]:
        """Lists active browser sessions via 'bsk session list --json'."""
        exe = bsk_bin or find_bsk_executable()
        if not exe:
            return []
        try:
            res = subprocess.run(
                [exe, "session", "list", "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            parsed = _parse_json_safely(res.stdout)
            if isinstance(parsed, list):
                return parsed
            if isinstance(parsed, dict) and "sessions" in parsed and isinstance(parsed["sessions"], list):
                return parsed["sessions"]
            return []
        except Exception:
            return []


ACCORDION_EXPANSION_SCRIPT = """
(() => {
    try {
        let clicked = 0;
        // Expand all closed details elements without re-closing via summary click
        document.querySelectorAll("details:not([open])").forEach(d => {
            d.open = true;
            clicked++;
        });
        // Click collapsed accordion / supplementary buttons & tabs
        const selectors = [
            "button[aria-expanded='false']",
            "a[aria-expanded='false']",
            "[role='button'][aria-expanded='false']",
            "[role='tab'][aria-expanded='false']",
            "[data-toggle='collapse']:not([aria-expanded='true'])",
            ".accordion-header:not([aria-expanded='true'])",
            ".accordion-button.collapsed",
            ".accordion-button[aria-expanded='false']"
        ].join(", ");
        const keywords = [
            "supp", "appendi", "extended", "additional", "data",
            "table", "material", "source", "esm", "file",
            "附", "补充", "支撑"
        ];
        document.querySelectorAll(selectors).forEach(b => {
            if (b.getAttribute("aria-expanded") === "true") return;
            if (b.tagName && b.tagName.toLowerCase() === "summary") {
                const parentDetails = b.closest("details");
                if (parentDetails && parentDetails.open) return;
            }
            const txt = (b.innerText || b.textContent || b.getAttribute("aria-label") || b.getAttribute("title") || "").toLowerCase();
            if (/delete|remove|edit|upload|publish|purchase|删除|移除|编辑|上传|发布|购买/i.test(txt)) return;
            if (keywords.some(k => txt.includes(k))) {
                try { b.click(); clicked++; } catch(e) {}
            }
        });
        try {
            window.scrollTo(0, Math.min(document.body.scrollHeight || 3000, 4000));
        } catch(e) {}
        if (clicked > 0) {
            return new Promise(resolve => setTimeout(() => resolve(clicked), 600));
        }
        return clicked;
    } catch(e) {
        return 0;
    }
})()
"""

SAFE_DOWNLOAD_CONTROL = r"""
(el) => {
    if (!el || el.disabled || el.hasAttribute('aria-expanded')) return false;
    const label = [el.textContent, el.value, el.getAttribute('aria-label'), el.title].join(' ');
    if (/\b(delete|remove|edit|upload|publish|submit|purchase|pay|replace)\b|删除|移除|编辑|上传|发布|提交|购买|支付|替换/i.test(label)) return false;
    return /\bdownload\b|下载/i.test(label);
}
"""

PAGE_EXTRACTION_SCRIPT = """
(() => {
    const safeDownload = """ + SAFE_DOWNLOAD_CONTROL + """;
    document.querySelectorAll('button, input[type="button"], input[type="submit"], a[role="button"]').forEach((el, i) => {
        el.removeAttribute('data-journal-download-selector');
        const label = [el.textContent, el.value, el.getAttribute('aria-label'), el.title].join(' ');
        if (safeDownload(el) && /(?:supplement|supporting|附表|补充|table\\s*[SA]\\d+)/i.test(label)) {
            if (!el.id) el.id = 'journal-download-control-' + i;
            el.setAttribute('data-journal-download-selector', '[id=' + JSON.stringify(el.id) + ']');
        }
    });
    return JSON.stringify({html: document.documentElement.outerHTML, url: window.location.href, title: document.title});
})()
"""

PAGE_META_SCRIPT = """
(() => {
    return JSON.stringify({
        url: window.location.href,
        title: document.title
    });
})()
"""


def fetch_page_via_browserskill(
    url_or_doi: str,
    wait_selector: Optional[str] = None,
    timeout: float = 45.0,
    browser: Optional[str] = None,
    tab_id: Optional[str] = None,
    expand_accordions: bool = True,
    session: Optional[BrowserSkillSession] = None,
    bsk_bin: Optional[str] = None,
    runtime=None,
) -> Tuple[str, Optional[int], str]:
    """
    Fetches an article page using Tencent BrowserSkill:
    1. Normalizes DOI if given as '10.xxxx/...'.
    2. Opens an isolated Agent Window session in the user's running browser (--no-focus)
       or borrows an existing user tab if tab_id is provided.
    3. Follows redirects naturally (e.g. doi.org -> sciencedirect.com).
    4. Automatically expands collapsed supplementary sections.
    5. Extracts DOM and landing URL together; falls back to get-html and URL metadata.
    6. Safely cleans up the session (if created internally).

    Returns: (html_content, status, final_url). status is None: BrowserSkill
    does not expose the navigation HTTP status, so no synthetic 200 is
    returned (H1). Callers must use supp_finder.page_fetch_is_failure()
    (unknown status + blocked-page features = failure) instead of
    treating ``status < 400`` as success.
    """
    if runtime is not None:
        session = runtime.get_session()
        tab_id = runtime.tab_id if tab_id is None else tab_id
    exe = bsk_bin or (session.bsk_bin if session else None) or find_bsk_executable()
    if not exe:
        raise BrowserSkillUnavailableError(
            "Tencent BrowserSkill (bsk) executable not found. "
            "Run 'python scripts/browserskill_adapter.py install' or install via https://github.com/Tencent/BrowserSkill"
        )

    # Normalize DOI input
    target = url_or_doi.strip()
    if target.startswith("10."):
        fetch_url = f"https://doi.org/{target}"
    else:
        fetch_url = target

    should_close_session = False
    sess = session
    if sess is None:
        sess = BrowserSkillSession(browser=browser, no_focus=True, bsk_bin=exe, timeout=timeout)
        sess.start()
        should_close_session = True
    elif not sess.session_id:
        sess.start()

    try:
        # If tab_id provided, borrow that existing user tab
        if tab_id:
            sess.tab_borrow(str(tab_id), timeout=min(timeout, 30.0))
        else:
            if not fetch_url:
                raise BrowserSkillExecutionError("A URL or an explicit tab ID is required")
            sess.navigate(fetch_url, timeout=timeout)

        # Expand collapsed supplementary accordions if requested
        if expand_accordions:
            try:
                sess.evaluate(ACCORDION_EXPANSION_SCRIPT, timeout=5.0)
            except Exception:
                pass

        # Wait for selector if specified
        if wait_selector:
            check_script = f"!!document.querySelector({json.dumps(wait_selector)})"
            start_t = time.monotonic()
            wait_limit = min(timeout, 15.0)
            while time.monotonic() - start_t < wait_limit:
                try:
                    exists = sess.evaluate(check_script, timeout=3.0)
                    if exists is True or str(exists).lower() == "true":
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            else:
                raise BrowserSkillExecutionError(f"Timed out waiting for selector: {wait_selector}")

        # Extract DOM, title, and final landing page URL
        final_html = ""
        final_url = None
        try:
            extracted_raw = sess.evaluate(PAGE_EXTRACTION_SCRIPT, timeout=15.0)
            if isinstance(extracted_raw, str):
                parsed_data = _parse_json_safely(extracted_raw)
                if isinstance(parsed_data, dict):
                    final_html = parsed_data.get("html") or ""
                    final_url = parsed_data.get("url")
            elif isinstance(extracted_raw, dict):
                final_html = extracted_raw.get("html") or ""
                final_url = extracted_raw.get("url")
        except Exception:
            pass

        # Fallback to get_html
        if not isinstance(final_html, str) or not final_html.strip():
            try:
                final_html = sess.get_html(timeout=15.0)
            except Exception:
                pass

        if not isinstance(final_html, str) or not final_html.strip():
            # Second fallback: direct outerHTML evaluate
            try:
                final_html = sess.evaluate("document.documentElement.outerHTML", timeout=10.0)
            except Exception:
                pass

        if not isinstance(final_html, str) or not final_html.strip():
            raise BrowserSkillExecutionError("Failed to extract HTML DOM from BrowserSkill session.")

        if not final_url:
            metadata = sess.evaluate(PAGE_META_SCRIPT, timeout=10.0)
            metadata = _parse_json_safely(metadata) if isinstance(metadata, str) else metadata
            if isinstance(metadata, dict):
                final_url = metadata.get("url") or final_url
        if not isinstance(final_url, str) or not final_url.startswith(("http://", "https://")):
            raise BrowserSkillExecutionError("Could not determine the article landing URL")
        sess.current_url = final_url
        # DOM retrieval has no HTTP status; reject challenge / login pages.
        # H1: use the shared page-level check (title + body features) rather
        # than the old title-only keyword list, so a Turnstile / login-wall
        # body under a normal title is no longer reported as an article.
        try:
            from supp_finder import is_blocked_page
            blocked = is_blocked_page(final_html)
        except ImportError:
            title_match = re.search(r"<title[^>]*>(.*?)</title>", final_html, re.I | re.S)
            title = title_match.group(1).strip().lower() if title_match else ""
            blocked = any(marker in title for marker in ("just a moment", "access denied", "attention required", "verify you are human"))
        if blocked:
            raise BrowserSkillExecutionError("Browser page requires verification or access; complete it in the browser and retry")

        return final_html, None, final_url

    finally:
        if should_close_session and sess:
            sess.stop()


def download_file_via_browserskill(
    url_or_ref: str,
    output_path: str,
    session: Optional[BrowserSkillSession] = None,
    referer: Optional[str] = None,
    browser: Optional[str] = None,
    bsk_bin: Optional[str] = None,
    timeout: float = 60.0,
    runtime=None,
    verify_control: bool = False,
) -> Optional[str]:
    """
    Downloads a supplementary file using BrowserSkill within an authenticated session.
    - If an active session is provided, reuses its existing page cookies and session state.
    - If no session is active, opens a session, navigates to referer (or file origin)
      to establish cookies/session context, downloads, and closes.
    Returns the saved file path if successful, or None on failure.
    """
    owned = False
    sess = session
    try:
        if runtime is not None:
            sess = runtime.get_session()
        if sess is None:
            sess = BrowserSkillSession(browser=browser, no_focus=True, bsk_bin=bsk_bin, timeout=timeout)
            owned = True
        if not sess.session_id:
            sess.start()
        # A caller-owned page already has the right context; never navigate a borrowed tab.
        if not sess.current_url and not sess.tab_id:
            origin = urlparse(url_or_ref)
            context_url = referer or (f"{origin.scheme}://{origin.netloc}/" if origin.scheme in ("http", "https") else None)
            if context_url:
                sess.navigate(context_url, timeout=min(timeout, 20.0))
                sess.current_url = context_url
        # Validate before replacing an existing file. Session.download already stages
        # transport output; this outer stage separates transport success from validity.
        from supp_finder import validate_downloaded_file
        output_abs = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(output_abs), exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".bsk-validate-", dir=os.path.dirname(output_abs)) as staging:
            staged = os.path.join(staging, os.path.basename(output_abs))
            if verify_control:
                checked = sess.evaluate("(" + SAFE_DOWNLOAD_CONTROL + ")(document.querySelector(" + json.dumps(url_or_ref) + "))", timeout=min(timeout, 10.0))
                if checked is not True:
                    raise BrowserSkillExecutionError("Control is not an explicit, safe download action")
            sess.download(url_or_ref, staged, timeout=timeout)
            valid, reason = validate_downloaded_file(staged)
            if not valid:
                raise BrowserSkillExecutionError(f"Invalid browser download: {reason}")
            os.replace(staged, output_abs)
        return output_path
    except BrowserSkillBindingError:
        raise
    except Exception as exc:
        print(f"  [BrowserSkill] Download failed: {exc}", file=sys.stderr)
        return None
    finally:
        if owned and sess:
            sess.stop()


class BrowserSkillRuntime:
    """One lazily opened, explicitly enabled browser session per downloader run."""

    def __init__(self, enabled=False, browser=None, tab_id=None, timeout=60.0):
        self.enabled = enabled
        self.browser = browser
        self.tab_id = tab_id
        self.timeout = timeout
        self.session = None
        self.failure = None

    def get_session(self):
        if not self.enabled:
            raise BrowserSkillUnavailableError("BrowserSkill is disabled; enable --bsk or --bsk-auto")
        error_type = BrowserSkillBindingError if self.browser or self.tab_id else BrowserSkillSessionError
        if self.failure:
            raise error_type(self.failure)
        if self.session is None:
            try:
                self.session = BrowserSkillSession(browser=self.browser, timeout=self.timeout)
                self.session.start()
                if self.tab_id:
                    self.session.tab_borrow(str(self.tab_id))
            except Exception as exc:
                self.failure = f"{exc}. Check bsk doctor and the browser extension connection."
                if self.session:
                    self.session.stop()
                raise error_type(self.failure) from exc
        return self.session

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.session:
            self.session.stop()


def add_browserskill_arguments(parser):
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--bsk", "--browserskill", dest="browserskill", action="store_true",
                       help="Prefer BrowserSkill for article pages and reuse its login session")
    modes.add_argument("--bsk-auto", action="store_true",
                       help="Enable BrowserSkill only when ordinary fetch/download methods fail")
    modes.add_argument("--no-bsk", action="store_true", help="Disable BrowserSkill (default)")
    parser.add_argument("--bsk-browser", default=None, help="Bind to a BrowserSkill browser instance ID or label")
    parser.add_argument("--bsk-tab", default=None, help="Borrow this user tab until the download run finishes")
    parser.add_argument("--install-bsk", action="store_true",
                        help="Ensure the BrowserSkill (bsk) CLI dependency is installed (Windows/macOS/Linux) before running")


def runtime_from_args(args, parser):
    if args.no_bsk and (args.bsk_browser or args.bsk_tab):
        parser.error("--no-bsk cannot be combined with --bsk-browser or --bsk-tab")
    if args.no_bsk and getattr(args, "install_bsk", False):
        parser.error("--no-bsk cannot be combined with --install-bsk")
    if getattr(args, "install_bsk", False):
        install_info = install_browserskill(run_doctor=False)
        print(f"  [BrowserSkill Setup] {install_info['message']}")
    if (args.bsk_browser or args.bsk_tab) and not args.bsk_auto:
        args.browserskill = True
    return BrowserSkillRuntime(enabled=args.browserskill or args.bsk_auto,
                               browser=args.bsk_browser, tab_id=args.bsk_tab,
                               timeout=getattr(args, "timeout", 60000) / 1000.0)


def main():
    parser = argparse.ArgumentParser(
        description="Tencent BrowserSkill (bsk) Adapter Interface for journal-supp-downloader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Commands:
  install                  Install BrowserSkill (bsk) CLI dependency for Windows/macOS/Linux
  status                   Check BrowserSkill installation, daemon, and connected browsers
  doctor                   Run 'bsk doctor' diagnostics
  sessions                 List active browser sessions ('bsk session list')
  tabs                     List open browser tabs ('bsk tab list')
  fetch <url_or_doi>       Fetch rendered page DOM via BrowserSkill Agent Window
  borrow-fetch <tab_id>    Borrow existing user tab, extract HTML DOM, and return tab
  observe <url_or_doi>     Inspect interactive page elements and visual refs (@e1, @e2)
  download <ref_or_url>    Download file or attachment using authenticated browser session
  stop-all                 Emergency cleanup of all BrowserSkill sessions
        """,
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Subcommand to execute")

    # Subcommand: install
    install_parser = subparsers.add_parser(
        "install",
        help="Ensure BrowserSkill (bsk) CLI is installed for the current OS (Windows/macOS/Linux)",
    )
    install_parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    install_parser.add_argument("--force", action="store_true", help="Reinstall even if bsk is already installed")
    install_parser.add_argument("--check-only", action="store_true", help="Check installation status without installing")
    install_parser.add_argument("--install-dir", default=None, help="Override target directory (default: ~/.local/bin)")
    install_parser.add_argument("--version", default=None, help="Pin specific bsk CLI version (e.g. 0.9.0)")
    install_parser.add_argument("--skip-doctor", action="store_true", help="Skip running 'bsk doctor' after setup")
    install_parser.add_argument(
        "--require-extension",
        action="store_true",
        help="Exit with non-zero status if browser extension is not connected yet",
    )
    install_parser.add_argument("--timeout", type=float, default=120.0, help="Download/installer timeout in seconds")

    # Subcommand: status
    status_parser = subparsers.add_parser("status", help="Check BrowserSkill health & connected browsers")
    status_parser.add_argument("--json", action="store_true", help="Emit structured diagnostics")

    # Subcommand: doctor
    subparsers.add_parser("doctor", help="Run bsk doctor")

    # Subcommand: sessions
    subparsers.add_parser("sessions", help="List active browser sessions")

    # Subcommand: tabs
    tab_p = subparsers.add_parser("tabs", help="List browser tabs available for borrowing")
    tab_p.add_argument("--scope", default="user", choices=["user", "all"], help="Scope of tabs (user or all)")

    # Subcommand: stop-all
    subparsers.add_parser("stop-all", help="Stop all running browser sessions")

    # Subcommand: fetch
    fetch_parser = subparsers.add_parser("fetch", help="Fetch rendered article page HTML via BrowserSkill")
    fetch_parser.add_argument("url_or_doi", help="Article URL or DOI (e.g. 10.1016/...)")
    fetch_parser.add_argument("-o", "--output", default=None, help="Save HTML to output file")
    fetch_parser.add_argument("--timeout", type=float, default=45.0, help="Timeout in seconds")
    fetch_parser.add_argument("--browser", default=None, help="Specific browser instance name or id")
    fetch_parser.add_argument("--wait-selector", default=None, help="Wait for specific CSS selector")

    # Subcommand: borrow-fetch
    borrow_p = subparsers.add_parser("borrow-fetch", help="Borrow existing user tab, extract DOM, and return")
    borrow_p.add_argument("tab_id", help="User tab ID to borrow")
    borrow_p.add_argument("-o", "--output", default=None, help="Save HTML to output file")
    borrow_p.add_argument("--timeout", type=float, default=45.0, help="Timeout in seconds")

    # Subcommand: observe
    obs_p = subparsers.add_parser("observe", help="Inspect interactive elements and refs on article page")
    obs_p.add_argument("url_or_doi", help="Article URL or DOI")
    obs_p.add_argument("--timeout", type=float, default=45.0, help="Timeout in seconds")

    # Subcommand: download
    dl_p = subparsers.add_parser("download", help="Download file attachment via authenticated session")
    dl_p.add_argument("target", help="Element reference (@eN) or download URL")
    dl_p.add_argument("-o", "--output", required=True, help="Local output file path")
    dl_p.add_argument("--referer", default=None, help="Article referer page URL")
    dl_p.add_argument("--timeout", type=float, default=60.0, help="Timeout in seconds")

    args = parser.parse_args()

    if args.subcommand == "install":
        try:
            info = install_browserskill(
                install_dir=args.install_dir,
                version=args.version,
                force=args.force,
                check_only=args.check_only,
                run_doctor=not args.skip_doctor,
                timeout=args.timeout,
            )
        except Exception as exc:
            if getattr(args, "json", False):
                print(json.dumps({"installed": False, "ready": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"Error installing BrowserSkill (bsk): {exc}", file=sys.stderr)
            sys.exit(1)

        ok_exit = bool(info["installed"]) and (not args.require_extension or bool(info["ready"]))
        if getattr(args, "json", False):
            print(json.dumps(info, ensure_ascii=False, indent=2))
            sys.exit(0 if ok_exit else 1)

        plat = info["platform"]
        print(f"BrowserSkill Setup ({plat['platform_key']}):")
        print(f"  CLI Installed:      {info['installed']} ({info['method'] or 'not installed'})")
        print(f"  Executable:         {info['bsk_path'] or 'Not found'}")
        print(f"  Version:            {info['version'] or 'N/A'}")
        print(f"  Daemon Running:     {info['daemon_running']}")
        print(f"  Browser Connected:  {info['browser_connected']}")
        if info.get("doctor_ok") is not None:
            print(f"  bsk doctor OK:      {info['doctor_ok']}")
        if info.get("doctor_output"):
            print("  bsk doctor output:")
            for line in str(info["doctor_output"]).splitlines():
                print(f"    {line}")
        print(f"  Status Message:     {info['message']}")
        if not info.get("browser_connected"):
            print("  Browser Extensions:")
            print(f"    Chrome / Chromium: {BSK_CHROME_EXTENSION_URL}")
            print(f"    Microsoft Edge:    {BSK_EDGE_EXTENSION_URL}")
        sys.exit(0 if ok_exit else 1)

    elif not args.subcommand or args.subcommand == "status":
        info = check_browserskill_status()
        ready = info["available"] and info["daemon_running"] and info["browser_connected"]
        if getattr(args, "json", False):
            print(json.dumps(info, ensure_ascii=False, indent=2))
            sys.exit(0 if ready else 1)
        print("Checking Tencent BrowserSkill status...")
        print(f"  Installed:          {info['available']}")
        print(f"  Executable:         {info['bsk_path'] or 'Not found'}")
        print(f"  Version:            {info['version'] or 'N/A'}")
        print(f"  Daemon Running:     {info['daemon_running']}")
        print(f"  Browser Connected:  {info['browser_connected']}")
        if info["browsers"]:
            print(f"  Connected Browsers: {info['browsers']}")
        print(f"  Status Message:     {info['message']}")
        sys.exit(0 if ready else 1)

    elif args.subcommand == "doctor":
        exe = find_bsk_executable()
        if not exe:
            print("Error: BrowserSkill (bsk) CLI is not installed.")
            sys.exit(1)
        res = subprocess.run([exe, "doctor"])
        sys.exit(res.returncode)

    elif args.subcommand == "sessions":
        sessions = BrowserSkillSession.list_sessions()
        if sessions:
            print(f"Active BrowserSkill sessions ({len(sessions)}):")
            for s in sessions:
                sid = s.get("id") or s.get("session_id") or "unknown"
                browser = s.get("browser") or s.get("browser_id") or "default"
                print(f"  - Session ID: {sid} (Browser: {browser})")
        else:
            print("No active BrowserSkill sessions found.")
        sys.exit(0)

    elif args.subcommand == "tabs":
        with BrowserSkillSession(no_focus=True) as sess:
            tabs = sess.tab_list(scope=args.scope)
            if tabs:
                print(f"Available {args.scope} tabs ({len(tabs)}):")
                for t in tabs:
                    tid = t.get("id") or t.get("tab_id")
                    title = t.get("title") or "Untitled"
                    url = t.get("url") or ""
                    print(f"  - [{tid}] {title} ({url})")
            else:
                print(f"No {args.scope} tabs found.")
        sys.exit(0)

    elif args.subcommand == "stop-all":
        success = BrowserSkillSession.stop_all()
        print("Stopped all sessions." if success else "Failed or no sessions running.")
        sys.exit(0 if success else 1)

    elif args.subcommand == "fetch":
        print(f"Fetching {args.url_or_doi} via Tencent BrowserSkill...")
        try:
            html, status, final_url = fetch_page_via_browserskill(
                args.url_or_doi,
                wait_selector=args.wait_selector,
                timeout=args.timeout,
                browser=args.browser,
            )
            print(f"  Status:    {status}")
            print(f"  Final URL: {final_url}")
            print(f"  DOM Size:  {len(html)} bytes")
            if args.output:
                with open(args.output, "w", encoding="utf-8") as f:
                    f.write(html)
                print(f"  Saved to:  {args.output}")
        except Exception as e:
            print(f"Error fetching page via BrowserSkill: {e}")
            sys.exit(1)

    elif args.subcommand == "borrow-fetch":
        print(f"Borrowing tab {args.tab_id} via Tencent BrowserSkill...")
        try:
            html, status, final_url = fetch_page_via_browserskill(
                url_or_doi="",
                tab_id=args.tab_id,
                timeout=args.timeout,
            )
            print(f"  Status:    {status}")
            print(f"  Final URL: {final_url}")
            print(f"  DOM Size:  {len(html)} bytes")
            if args.output:
                with open(args.output, "w", encoding="utf-8") as f:
                    f.write(html)
                print(f"  Saved to:  {args.output}")
        except Exception as e:
            print(f"Error borrowing tab via BrowserSkill: {e}")
            sys.exit(1)

    elif args.subcommand == "observe":
        print(f"Observing elements on {args.url_or_doi}...")
        with BrowserSkillSession(no_focus=True, timeout=args.timeout) as sess:
            sess.navigate(args.url_or_doi, timeout=args.timeout)
            obs = sess.observe(timeout=args.timeout)
            print(json.dumps(obs, indent=2, ensure_ascii=False) if isinstance(obs, (dict, list)) else obs)
        sys.exit(0)

    elif args.subcommand == "download":
        print(f"Downloading {args.target} via BrowserSkill...")
        res = download_file_via_browserskill(
            args.target,
            args.output,
            referer=args.referer,
            timeout=args.timeout,
        )
        if res and os.path.exists(res):
            print(f"  Downloaded: {res} ({os.path.getsize(res)} bytes)")
            sys.exit(0)
        else:
            print(f"  Failed to download {args.target}")
            sys.exit(1)


if __name__ == "__main__":
    main()
