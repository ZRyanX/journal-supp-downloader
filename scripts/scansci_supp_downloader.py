#!/usr/bin/env python3
"""
ScanSci PDF Integrated Supplementary Downloader v3
===================================================
Multi-tier approach for downloading supplementary materials from Elsevier
and other publishers:

  Tier A (instant)  – Elsevier API campus-IP (API Key + 机构IP, ~3s total)
  Tier 0 (fastest)  – Elsevier CDN brute-force (no auth, ~1s per file)
  Tier 1 (fast)     – Publisher direct + cookies (requests, ~3s)
  Tier 2 (moderate) – Scrapling StealthyFetcher (bypasses Cloudflare, ~15s)

Integrates with scansci-pdf config (campus network, API keys, cookies).
"""

import argparse
import html
import os
import re
import sys

# Reconfigure stdout/stderr to UTF-8 to prevent encoding crashes on Windows cp936 console
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8')

import json
import threading
import time
import subprocess
import urllib3
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import urljoin, urlparse

# Suppress SSL warnings for expired WebVPN certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

import importlib.util

# Ensure scripts directory and scansci_pdf are in path (prefer installed package if available)
scripts_dir = os.path.dirname(os.path.abspath(__file__))
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

if importlib.util.find_spec("scansci_pdf") is None:
    for _scansci_candidate in (
        Path(__file__).resolve().parents[1] / "scansci-pdf" / "src",
        Path(__file__).resolve().parents[2] / "scansci-pdf" / "src",
    ):
        if _scansci_candidate.is_dir() and str(_scansci_candidate) not in sys.path:
            sys.path.append(str(_scansci_candidate))

import requests

# Import unified candidate recognition and file validation module
from supp_finder import (
    find_all_candidates,
    validate_downloaded_file,
    single_line,
    remove_invalid_existing_download,
    sanitize_filename,
    extract_filename_from_url,
    extract_filename_from_content_disposition,
    infer_file_extension,
    cookies_to_dict,
    extract_effective_base_url,
    detect_declared_supplement_count,
    is_result_obviously_incomplete,
    Candidate,
    FindingDiagnostics,
    DATA_EXTENSIONS,
    MMC_PATTERN,
    SUPP_KEYWORD_PATTERN,
    fetch_sciengine_api_candidates,
    load_local_skill_config,
    configure_session_direct,
    TABLE_FILENAME_PATTERN,
    TABLE_LABEL_PATTERN,
    EXCLUDE_URL_PATTERNS,
    ARTICLE_FIGURE_PATTERN,
    is_excluded_url,
    is_article_figure_url,
    check_data_extension,
    filename_dedup_key,
    _normalize_url_for_dedup,
    dedupe_candidates,
    is_explicit_supp_table,
    is_table_text_or_attribute,
    should_match_candidate,
    load_download_manifest,
    save_download_manifest,
    manifest_entry_url,
    record_manifest_entry,
    disambiguate_target_filename,
    extract_article_title,
    expand_page_accordions_action,
    SUPP_WAIT_SELECTOR,
    ensure_inferred_extension_on_disk,
    is_placeholder_or_blocked_title,
    migrate_or_merge_article_dir,
    is_blocked_page,
    page_fetch_is_failure,
    strip_nonvisible_html,
    temp_path_for,
    commit_temp_file,
    discard_temp_file,
    write_bytes_chunked,
    # P1-CE: shared phase budget + download priority order.
    DEFAULT_PHASE_TIMEOUT_SECONDS,
    resolve_phase_timeout,
    sort_candidates_by_priority,
    # P1 round-3 minor (a): MITM-proxy certificate trust for the browser
    # layer (first call and every retry carry the same config).
    proxy_browser_trust_kwargs,
    # P1 H-1: independent budget for the browser fallback.
    DEFAULT_BROWSER_GOTO_TIMEOUT_SECONDS,
    DEFAULT_BROWSER_FALLBACK_BUDGET_SECONDS,
    BrowserFallbackBudget,
    RepoBrowserSession,
    browser_budget_from_args,
    ensure_phase_browser_budget,
    stealthy_fetch_bounded,
    start_managed_stealthy_session,
    close_managed_stealthy_session,
    has_system_chrome,
    has_gui_display,
    add_auto_browser_arguments,
    run_auto_browser_recovery,
)

try:
    from playwright_utils import (
        normalize_playwright_cookies,
        discover_active_cdp_port,
        resolve_cdp_ws_url,
        extract_cdp_cookies,
        merge_cookies,
        fetch_page_via_cdp,
        download_via_playwright_request,
        is_persistent_profile_enabled,
        set_thread_persistent_profile,
    )
except ImportError:
    normalize_playwright_cookies = lambda c, default_url=None: c
    discover_active_cdp_port = lambda profile_paths=None: None
    resolve_cdp_ws_url = lambda ep, timeout=1.0: None
    extract_cdp_cookies = lambda ep, timeout=4.0: []
    merge_cookies = lambda a, b: list(a or []) + list(b or [])
    download_via_playwright_request = lambda *a, **k: (False, "playwright_utils unavailable")
    is_persistent_profile_enabled = lambda no_persistent_profile=False, config=None: not no_persistent_profile
    set_thread_persistent_profile = lambda **k: (None, None)
from browserskill_adapter import (
    BrowserSkillError,
    BrowserSkillRuntime,
    add_browserskill_arguments,
    check_browserskill_status,
    runtime_from_args,
    fetch_page_via_browserskill,
    download_file_via_browserskill,
)


from discovery_state import DiscoveryEvidence, MirrorDiscovery, download_with_recovery
from repository_resolver import (
    clone_candidate_with_url,
    discover_diva_candidates,
    discover_figshare_by_doi,
    discover_gsa_figshare_candidates,
    expand_repository_candidates,
    extract_crossref_chooser_urls,
    get_alternate_chooser_urls,
    is_crossref_chooser_url,
    is_diva_target,
    is_gsa_or_gsw_target,
    iter_download_fallback_routes,
)
from oa_resolver import (
    DEFAULT_UNPAYWALL_EMAIL,
    resolve_oa_info,
    is_doi,
    extract_doi,
    extract_doi_from_html,
)
from springer_tdm import (
    discover_springer_tdm,
    extract_springer_1007_doi,
    format_springer_tdm_status_message,
)
from markitdown_converter import convert_directory_supplements, is_markitdown_available

# Try importing scrapling
try:
    from scrapling.fetchers import Fetcher, StealthyFetcher
    HAS_SCRAPLING = True
except ImportError:
    HAS_SCRAPLING = False

# Try importing scansci_pdf components (compatible with v1.5.0, v1.21.0+, and standalone)
_scansci_load_config = None
_scansci_default_config = None
_scansci_webvpn_session_status = None
_scansci_is_campus_connector_mode = None
_scansci_get_socks5_proxy = None
_scansci_get_ezproxy_base = None
_scansci_make_ezproxy_url = None
_scansci_ezproxy_cookie_path = None
_scansci_configured_proxy = None
_scansci_allow_self_signed = None
_scansci_is_challenge_page = None
_scansci_is_elsevier_crasolve = None

try:
    import logging as _logging

    _bb_logger = _logging.getLogger("scansci_pdf.browser_backend")
    _prev_bb_level = _bb_logger.level
    _bb_logger.setLevel(_logging.ERROR)
    try:
        import scansci_pdf
        from scansci_pdf.config import load_config as _scansci_load_config
        from scansci_pdf.config import DEFAULT_CONFIG as _scansci_default_config
        from scansci_pdf.browser_cookies import inject_cookies, load_saved_cookies
        from scansci_pdf.sources.vpnsci import (
            convert_url,
            vpnsci_is_configured,
            _get_webvpn_base,
            vpnsci_cookie_path,
        )
    finally:
        _bb_logger.setLevel(_prev_bb_level)

    try:
        from scansci_pdf.sources.instsci import (
            _load_cookies as load_webvpn_cookies,
            session_status as _scansci_webvpn_session_status,
            _is_campus_connector_mode as _scansci_is_campus_connector_mode,
            _get_socks5_proxy as _scansci_get_socks5_proxy,
        )
    except ImportError:
        try:
            from scansci_pdf.sources.vpnsci import _load_cookies as load_webvpn_cookies
        except ImportError:
            load_webvpn_cookies = None

    try:
        from scansci_pdf.sources.ezproxy import (
            _get_ezproxy_base as _scansci_get_ezproxy_base,
            _make_ezproxy_url as _scansci_make_ezproxy_url,
            _ezproxy_cookie_path as _scansci_ezproxy_cookie_path,
        )
    except ImportError:
        pass

    try:
        from scansci_pdf.network import (
            configured_proxy as _scansci_configured_proxy,
            allow_self_signed as _scansci_allow_self_signed,
        )
    except ImportError:
        pass

    try:
        from scansci_pdf.publisher_strategies import (
            _is_challenge_page as _scansci_is_challenge_page,
            _is_elsevier_crasolve as _scansci_is_elsevier_crasolve,
        )
    except ImportError:
        try:
            from scansci_pdf._publisher_strategies_core import (
                _is_challenge_page as _scansci_is_challenge_page,
                _is_elsevier_crasolve as _scansci_is_elsevier_crasolve,
            )
        except ImportError:
            pass

    HAS_SCANSCI = True
except ImportError as e:
    _scansci_load_config = None
    HAS_SCANSCI = False
    print(f"Warning: scansci_pdf not found. Running in standalone mode. Error: {e}")


def load_config():
    """Load scansci-pdf config merged with local skill .env / config.local.json overrides."""
    cfg = _scansci_load_config() if (HAS_SCANSCI and _scansci_load_config is not None) else {}
    local_cfg = load_local_skill_config()
    for key, val in local_cfg.items():
        if key == "is_campus_network":
            if val or key not in cfg:
                cfg[key] = val
        elif val not in (None, "") and not cfg.get(key):
            cfg[key] = val
    return cfg


def resolve_scansci_proxy(config=None, cli_proxy=None):
    """Resolve explicit proxy: CLI --proxy > SCANSCI_PDF_PROXY env > network_proxy config."""
    if cli_proxy:
        return str(cli_proxy).strip()
    env_proxy = os.environ.get("SCANSCI_PDF_PROXY", "").strip()
    if env_proxy:
        return env_proxy
    if HAS_SCANSCI and _scansci_configured_proxy is not None:
        try:
            px = str(_scansci_configured_proxy(config) or "").strip()
            if px:
                return px
        except Exception:
            pass
    return str((config or {}).get("network_proxy") or "").strip() or None


def _parse_cookie_file_items_standalone(cookie_file: str):
    """Load cookie items from JSON list/dict or Netscape cookies.txt."""
    with open(cookie_file, "r", encoding="utf-8") as f:
        raw = f.read()
    if not raw.strip():
        return []
    try:
        cdata = json.loads(raw)
        if isinstance(cdata, list):
            return cdata
        if isinstance(cdata, dict):
            if isinstance(cdata.get("cookies"), list):
                return cdata["cookies"]
            return [
                {"name": k, "value": str(v), "path": "/"}
                for k, v in cdata.items()
                if isinstance(v, (str, int, float, bool))
            ]
    except Exception:
        pass
    items = []
    for raw_line in raw.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line.strip():
            continue
        stripped = line.lstrip()
        if stripped.startswith("#") and not stripped.startswith("#HttpOnly_"):
            continue
        if stripped.startswith("#HttpOnly_"):
            line = stripped[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) >= 7:
            domain, _flag, path, secure, expires, name, value = parts[:7]
            if name:
                c = {
                    "domain": domain,
                    "path": path or "/",
                    "secure": secure.upper() == "TRUE",
                    "name": name,
                    "value": value,
                }
                if re.match(r"^\d+(?:\.\d+)?$", expires.strip()):
                    exp_val = int(float(expires.strip()))
                    if exp_val > 0:
                        c["expires"] = exp_val
                items.append(c)
    return items


def load_saved_cookies_standalone():
    """Load cookies in standalone mode from local cookies.json, login wizard profile, and Zotero/CNKI stores."""
    paths = [
        os.path.abspath("cookies.json"),
        os.path.expanduser("~/.journal_supp_downloader_profile/cookies.json"),
        os.path.expanduser("~/.zotero_crawl4ai_cookies.json"),
        os.path.expanduser("~/cnki_cookies.txt"),
    ]
    all_cookies = []
    seen_keys = set()
    for p in paths:
        if os.path.exists(p):
            try:
                items = _parse_cookie_file_items_standalone(p)
                for c in items:
                    if isinstance(c, dict) and c.get("name"):
                        k = (c.get("domain", ""), c.get("name", ""), c.get("path", "/"))
                        if k not in seen_keys:
                            seen_keys.add(k)
                            all_cookies.append(c)
            except Exception:
                pass
    return all_cookies


# ── Helpers ──────────────────────────────────────────────────────────────────

# P1-D (50-paper test, Cause D): the scansci browser layer had no --proxy
# and every StealthyFetcher.fetch / StealthySession call ran with
# proxy=None, so in a proxy-only environment every browser attempt died
# with ERR_TUNNEL_CONNECTION_FAILED -- 521/584 FAILs in the P1 retest --
# and each candidate burned its own retries until the time budget ran out.
# The proxy value uses the same syntax as journal_downloader.py
# (--proxy http://[user:pass@]host:port) and is plumbed unchanged to
# StealthyFetcher.fetch and, as a Playwright proxy dict, to StealthySession
# (which builds the launch_persistent_context underneath).
# CDP / BrowserSkill paths attach to a live browser that was launched
# elsewhere, so no per-request proxy can be injected there; they are
# intentionally untouched.

TUNNEL_ERROR_MARKER = "ERR_TUNNEL_CONNECTION_FAILED"
DEFAULT_TUNNEL_FAILURE_THRESHOLD = 3
# Log line printed when a host is abandoned early (kept verbatim: tests
# and the P1 report grep for this phrase).
TUNNEL_FAST_FAIL_MESSAGE = "隧道连续失败、提前放弃该站点"


def is_tunnel_error(error):
    """True when an exception/message is a browser tunnel failure, i.e. the
    browser could not reach the site at all (proxy missing / proxy down),
    as opposed to an HTTP error or a blocked page."""
    return TUNNEL_ERROR_MARKER in str(error or "")


def _tunnel_host_key(url_or_host):
    """Normalize a URL (or bare host) to the per-host breaker key."""
    text = str(url_or_host or "").strip().lower()
    if not text:
        return ""
    if "://" not in text:
        return text.split("/")[0].split(":")[0]
    try:
        return urlparse(text).hostname or text
    except Exception:
        return text


def tunnel_failure_host(url):
    """Public alias: host (lowercased) a URL belongs to for tunnel accounting."""
    return _tunnel_host_key(url)


def redact_proxy_url(proxy):
    """Proxy URL with any password masked, for safe log lines."""
    if not proxy:
        return ""
    text = str(proxy)
    try:
        parsed = urlparse(text)
        if parsed.password:
            return text.replace(f":{parsed.password}@", ":****@", 1)
    except Exception:
        pass
    return text


def playwright_proxy_config(proxy):
    """Convert a --proxy value to the Playwright proxy dict scrapling
    passes to launch_persistent_context: {"server", "username", "password"}.
    Accepts the same ``http://[user:pass@]host:port`` string as
    journal_downloader.py (or an already-built dict, returned as-is).
    Returns None for an empty value; raises ValueError for a value with
    no host so a typo'd proxy fails fast instead of silently going direct.
    """
    if not proxy:
        return None
    if isinstance(proxy, dict):
        return dict(proxy)
    parsed = urlparse(str(proxy))
    try:
        port = parsed.port
    except ValueError:
        raise ValueError(
            f"Invalid proxy URL (expected http://[user:pass@]host:port): {redact_proxy_url(proxy)!r}"
        ) from None
    if not parsed.hostname:
        raise ValueError(
            f"Invalid proxy URL (expected http://[user:pass@]host:port): {redact_proxy_url(proxy)!r}"
        )
    server = f"{parsed.scheme or 'http'}://{parsed.hostname}"
    if port:
        server += f":{port}"
    config = {"server": server}
    if parsed.username:
        config["username"] = parsed.username
    if parsed.password:
        config["password"] = parsed.password
    return config


class TunnelFailureTracker:
    """Per-host circuit breaker for browser tunnel failures.

    Counts *consecutive* ERR_TUNNEL_CONNECTION_FAILED failures per host:
    any non-tunnel failure is ignored and any browser success resets the
    count, so a transient blip does not trip the breaker and a recovered
    host is usable again. Once the count reaches ``threshold`` the host is
    tripped: callers must skip further browser attempts for it instead of
    retrying every candidate. Thread-safe; one instance is shared by all
    browser attempts within a run.
    """

    def __init__(self, threshold=DEFAULT_TUNNEL_FAILURE_THRESHOLD):
        self.threshold = max(1, int(threshold))
        self._counts = {}
        self._tripped = set()
        self._skip_announced = set()
        self._lock = threading.Lock()

    def consecutive_failures(self, url_or_host):
        """Consecutive tunnel failures recorded for this host (0 if none)."""
        with self._lock:
            return self._counts.get(_tunnel_host_key(url_or_host), 0)

    def is_tripped(self, url_or_host):
        """True once this host reached the failure threshold."""
        return self.consecutive_failures(url_or_host) >= self.threshold

    def record_failure(self, url_or_host, error):
        """Record one failure. Only tunnel errors count. Returns True when
        this failure *newly* trips the threshold (the caller should log
        the fast-fail line exactly then); False otherwise."""
        if not is_tunnel_error(error):
            return False
        host = _tunnel_host_key(url_or_host)
        if not host:
            return False
        with self._lock:
            count = self._counts.get(host, 0) + 1
            self._counts[host] = count
            if count < self.threshold:
                return False
            newly = host not in self._tripped
            self._tripped.add(host)
            return newly

    def record_success(self, url_or_host):
        """A browser success for this host clears its failure count."""
        host = _tunnel_host_key(url_or_host)
        if not host:
            return
        with self._lock:
            self._counts.pop(host, None)
            self._tripped.discard(host)
            self._skip_announced.discard(host)

    def take_skip_notice(self, url_or_host):
        """True only the first time a tripped host's skip is noticed, so
        the 'skipping browser' line is logged once per host per run
        instead of once per candidate."""
        host = _tunnel_host_key(url_or_host)
        with self._lock:
            if host in self._skip_announced:
                return False
            self._skip_announced.add(host)
            return True

    def reset(self, host=None):
        """Clear counts (one host, or all hosts when host is None)."""
        with self._lock:
            if host is None:
                self._counts.clear()
                self._tripped.clear()
                self._skip_announced.clear()
            else:
                key = _tunnel_host_key(host)
                self._counts.pop(key, None)
                self._tripped.discard(key)
                self._skip_announced.discard(key)


# Shared breaker for one run; run_download() resets it and applies the
# CLI threshold. Callers may pass their own tracker (tests do) instead.
_TUNNEL_TRACKER = TunnelFailureTracker()


def get_tunnel_tracker():
    """The run-shared tunnel failure tracker."""
    return _TUNNEL_TRACKER


def reset_tunnel_failure_tracker():
    """Clear the run-shared tracker (fresh run / test isolation)."""
    _TUNNEL_TRACKER.reset()


def resolve_doi_url(doi_or_url):
    """
    Resolve a DOI or DOI URL to its final destination publisher URL.
    Handles '10.xxxx/...', 'https://doi.org/...', and 'http://dx.doi.org/...'.
    Uses curl (cross-platform) as robust fallback for SSL/proxy issues.
    """
    doi_or_url = (doi_or_url or "").strip()
    if not doi_or_url:
        return ""

    # If it's already a direct publisher URL (not a doi.org link), return directly
    if doi_or_url.startswith("http") and "doi.org" not in doi_or_url:
        return doi_or_url

    if doi_or_url.startswith("http"):
        url = doi_or_url
        doi = doi_or_url.split("doi.org/")[-1].strip("/")
    else:
        doi = doi_or_url
        url = f"https://doi.org/{doi}"

    print(f"Resolving DOI: {doi} via doi.org ...")

    def _unwrap_resolved(resolved_url: str, html_hint: str = "") -> str:
        if not resolved_url or not resolved_url.startswith("http") or "doi.org" in resolved_url:
            return ""
        if is_crossref_chooser_url(resolved_url):
            if not html_hint:
                try:
                    c_resp = requests.get(
                        resolved_url,
                        timeout=15,
                        verify=False,
                        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
                    )
                    if c_resp.status_code < 400:
                        html_hint = c_resp.text or ""
                except Exception:
                    pass
            chooser_urls = extract_crossref_chooser_urls(html_str=html_hint, doi=doi)
            if chooser_urls:
                print(f"  [chooser] Unwrapped Crossref chooser -> {chooser_urls[0]}")
                return chooser_urls[0]
            return ""
        return resolved_url

    # Method 1: Requests (HEAD)
    try:
        resp = requests.head(url, allow_redirects=True, timeout=15, verify=False,
                             headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        resolved = _unwrap_resolved(resp.url)
        if resolved:
            print(f"  [requests] Resolved to: {resolved}")
            return resolved
    except Exception:
        pass

    # Method 2: Requests (GET, stream)
    try:
        resp = requests.get(url, allow_redirects=True, timeout=15, stream=True, verify=False,
                            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
        html_snip = ""
        if is_crossref_chooser_url(resp.url or ""):
            try:
                html_snip = resp.text or ""
            except Exception:
                html_snip = ""
        resp.close()
        resolved = _unwrap_resolved(resp.url, html_hint=html_snip)
        if resolved:
            print(f"  [requests] Resolved to: {resolved}")
            return resolved
    except Exception:
        pass

    # Method 3: curl (using subprocess, cross-platform)
    try:
        curl_cmd = "curl.exe" if sys.platform.startswith("win") else "curl"
        null_dev = "NUL" if sys.platform.startswith("win") else "/dev/null"
        cmd = [curl_cmd, "--noproxy", "*", "-w", "%{url_effective}", "-o", null_dev, "-s", "-L", url]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        out = res.stdout.strip()
        resolved = _unwrap_resolved(out)
        if resolved:
            print(f"  [{curl_cmd}] Resolved to: {resolved}")
            return resolved
    except Exception:
        pass

    # Method 4: Scrapling Fetcher (if available)
    if HAS_SCRAPLING:
        try:
            from scrapling import Fetcher
            r = Fetcher.get(url, stealthy_headers=True, timeout=15)
            resolved = _unwrap_resolved(getattr(r, "url", "") or "", html_hint=getattr(r, "text", "") or "")
            if resolved:
                print(f"  [scrapling] Resolved to: {resolved}")
                return resolved
        except Exception:
            pass

    # Method 4.5: Unpaywall & OpenAlex API resolution (fast, authoritative)
    if doi and is_doi(doi):
        try:
            oa_res = resolve_oa_info(doi, timeout=8)
            if oa_res and oa_res.publisher_url and "doi.org" not in oa_res.publisher_url:
                print(f"  [oa_resolver:{oa_res.source}] Resolved to: {oa_res.publisher_url}")
                return oa_res.publisher_url
        except Exception:
            pass

    # Method 5: Publisher direct constructor heuristics (fallback if everything else fails)
    if "10.1007" in doi or "10.1038" in doi:
        fallback = f"https://link.springer.com/article/{doi}"
        print(f"  [fallback] Springer/Nature URL: {fallback}")
        return fallback

    print(f"  [warning] Resolution failed, using default: {url}")
    return url


def is_data_url(url, text=""):
    """Check if URL or (URL + text) points to supplementary/data file via unified matcher (F1)."""
    if not url:
        return False
    matched, _ = should_match_candidate(url, text=text)
    return matched


def extract_pii_from_url(url):
    """Extract Elsevier PII from a URL or DOI string, stripping formatting characters."""
    if not url:
        return None
    url_str = str(url)
    m = re.search(r"pii/([A-Z0-9().-]+)", url_str, re.IGNORECASE)
    if m:
        cleaned = re.sub(r"[^A-Z0-9]", "", m.group(1), flags=re.IGNORECASE)
        if cleaned:
            return cleaned
    m_cell = re.search(
        r"(?:cell\.com|thelancet\.com)/[^?#]*/(?:fulltext|pdf|abs|article|retrieve)/([S0-9X().-]{10,})",
        url_str,
        re.IGNORECASE,
    )
    if m_cell:
        cleaned = re.sub(r"[^A-Z0-9]", "", m_cell.group(1), flags=re.IGNORECASE)
        if len(cleaned) >= 10:
            return cleaned
    return None


def normalize_url(url):
    """Rewrite linkinghub.elsevier.com or ScienceDirect abs/pdfft URLs → canonical www.sciencedirect.com URL."""
    if not url:
        return url
    if "linkinghub.elsevier.com/retrieve/pii/" in url:
        raw_tail = url.split("/retrieve/pii/")[-1].split("?")[0].split("#")[0].strip("/")
        pii = extract_pii_from_url(f"pii/{raw_tail}") or raw_tail
        return f"https://www.sciencedirect.com/science/article/pii/{pii}"
    if "sciencedirect.com/science/article/" in url:
        pii = extract_pii_from_url(url)
        if pii and (
            "/abs/pii/" in url
            or "/pdfft" in url
            or url.split("?")[0].split("#")[0].rstrip("/").endswith("/pdf")
        ):
            return f"https://www.sciencedirect.com/science/article/pii/{pii}"
    return url


def find_supplementary_links(html_content, base_url, original_url=None):
    """Scan HTML content for supplementary material links (uses unified supp_finder)."""
    diag = find_all_candidates(html_content, base_url, original_url=original_url or base_url)
    return sorted({c.url for c in diag.candidates})


# ── Cookie Loading ───────────────────────────────────────────────────────────

def _scansci_cache_dir(config):
    default_cache = (
        _scansci_default_config.get("cache_dir")
        if isinstance(_scansci_default_config, dict) and _scansci_default_config.get("cache_dir")
        else str(Path.home() / ".scansci-pdf" / "cache")
    )
    return Path((config or {}).get("cache_dir") or default_cache).expanduser()


def _is_webvpn_enabled(config):
    cfg = config or {}
    return bool(cfg.get("vpnsci_enabled") or cfg.get("instsci_enabled"))


def _is_campus_connector_active(config):
    if not HAS_SCANSCI or _scansci_is_campus_connector_mode is None:
        return False
    try:
        return bool(_scansci_is_campus_connector_mode(config or {}))
    except Exception:
        return False


def _should_allow_self_signed_tls(config, no_vpn=False):
    cfg = config or {}
    if HAS_SCANSCI and _scansci_allow_self_signed is not None:
        try:
            if _scansci_allow_self_signed(cfg):
                return True
        except Exception:
            pass
    if cfg.get("institutional_allow_self_signed"):
        return True
    if not no_vpn and _is_webvpn_enabled(cfg) and not _is_campus_connector_active(cfg):
        return True
    return False


def _resolve_webvpn_base_safe(config):
    if HAS_SCANSCI:
        try:
            base = _get_webvpn_base(config)
            if base:
                return base
        except Exception:
            pass
    return (config or {}).get("vpnsci_base_url") or (config or {}).get("instsci_base_url") or (config or {}).get("webvpn_base", "")


def _carsi_cookie_files(config):
    cfg = config or {}
    custom_dir = cfg.get("carsi_cookie_dir")
    carsi_dir = Path(custom_dir).expanduser() if custom_dir else (_scansci_cache_dir(cfg) / "carsi_cookies")
    if carsi_dir.is_dir():
        return sorted(carsi_dir.glob("*.json"))
    return []


def _load_ezproxy_cookies_list(config):
    cfg = config or {}
    paths = []
    if HAS_SCANSCI and _scansci_ezproxy_cookie_path is not None:
        try:
            paths.append(Path(_scansci_ezproxy_cookie_path(cfg)))
        except Exception:
            pass
    paths.append(_scansci_cache_dir(cfg) / "ezproxy_cookies.json")
    seen = set()
    items = []
    for p in paths:
        if p in seen or not p.exists():
            continue
        seen.add(p)
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(loaded, list):
                items.extend(c for c in loaded if isinstance(c, dict))
        except Exception:
            pass
    return items


def load_vpnsci_cookies_unified(config):
    """Load WebVPN cookies from vpnsci/instsci cookie files (v1.5.0 and v1.21.0+ compatible)."""
    if not HAS_SCANSCI:
        return {}
    cache_dir = _scansci_cache_dir(config)
    paths = []
    try:
        paths.append(Path(vpnsci_cookie_path(config)))
    except Exception:
        pass
    for fname in (
        "vpnsci-cookies.json",
        "vpnsci_cookies.json",
        "instsci-cookies.json",
        "instsci_cookies.json",
    ):
        candidate = cache_dir / fname
        if candidate not in paths:
            paths.append(candidate)

    jar = {}
    for path in paths:
        if path.exists():
            try:
                cookies = json.loads(path.read_text(encoding="utf-8"))
                for c in cookies:
                    name = c.get("name")
                    value = c.get("value")
                    if name and value is not None:
                        jar[name] = value
            except Exception:
                pass
    return jar


def load_all_scansci_cookies(config, no_vpn=False):
    """Load and merge all scansci-pdf cookies (WebVPN, publisher, CARSI, EZProxy) as Playwright list."""
    cookies = []

    # 1. WebVPN cookies
    if not no_vpn and _is_webvpn_enabled(config):
        try:
            vpn_cookies = load_vpnsci_cookies_unified(config)
            base_url = _resolve_webvpn_base_safe(config)
            domain = base_url.split("://")[-1].split(":")[0] if "://" in base_url else (base_url or "localhost")
            for name, value in vpn_cookies.items():
                cookies.append({
                    "name": name, "value": value, "domain": domain,
                    "path": "/", "secure": False, "httpOnly": False,
                })
        except Exception:
            pass

    # 2. Publisher cookies
    try:
        for c in load_saved_cookies(config):
            cookies.append({
                "name": c["name"], "value": c["value"],
                "domain": c.get("domain", ""), "path": c.get("path", "/"),
                "secure": c.get("secure", False), "httpOnly": c.get("httpOnly", False),
            })
    except Exception:
        pass

    # 3. CARSI cookies
    for cf in _carsi_cookie_files(config):
        try:
            for c in json.loads(cf.read_text(encoding="utf-8")):
                cookies.append({
                    "name": c.get("name", ""), "value": c.get("value", ""),
                    "domain": c.get("domain", ""), "path": c.get("path", "/"),
                    "secure": c.get("secure", False), "httpOnly": c.get("httpOnly", False),
                })
        except Exception:
            pass

    # 4. EZProxy cookies
    if not no_vpn and (config or {}).get("ezproxy_enabled"):
        for c in _load_ezproxy_cookies_list(config):
            cookies.append({
                "name": c.get("name", ""), "value": c.get("value", ""),
                "domain": c.get("domain", ""), "path": c.get("path", "/"),
                "secure": c.get("secure", False), "httpOnly": c.get("httpOnly", False),
            })

    # Deduplicate
    deduped = {}
    for c in cookies:
        if not c.get("name") or not c.get("domain"):
            continue
        key = (c["name"], c["domain"], c.get("path", "/"))
        deduped[key] = c
    return list(deduped.values())


def _setup_authenticated_session_and_cookies(config, args, cdp_target=None):
    """
    Create a requests.Session and Playwright cookie list populated uniformly from:
    1. scansci-pdf publisher cookies, WebVPN cookies, CARSI cookies, and EZProxy cookies (when HAS_SCANSCI)
    2. standalone local cookies.json / ~/.journal_supp_downloader_profile/cookies.json
    3. live CDP browser cookies (when cdp_target is provided)
    """
    no_vpn = getattr(args, "no_vpn", False)
    effective_proxy = getattr(args, "proxy", None) or resolve_scansci_proxy(config)
    session = configure_session_direct(requests.Session(), proxy=effective_proxy)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    })
    session.verify = not _should_allow_self_signed_tls(config, no_vpn=no_vpn)
    play_cookies = []

    if getattr(args, "no_cookies", False):
        return session, play_cookies

    if HAS_SCANSCI:
        try:
            inject_cookies(session, config)
        except Exception:
            pass
        # Inject WebVPN cookies into requests session as well
        if not no_vpn and _is_webvpn_enabled(config):
            try:
                vpn_cookies = load_vpnsci_cookies_unified(config)
                base_url = _resolve_webvpn_base_safe(config)
                domain = base_url.split("://")[-1].split(":")[0] if "://" in base_url else None
                for name, value in vpn_cookies.items():
                    session.cookies.set(name, value, domain=domain, path="/")
            except Exception:
                pass
        # Inject CARSI cookies into requests session
        for cf in _carsi_cookie_files(config):
            try:
                for c in json.loads(cf.read_text(encoding="utf-8")):
                    if c.get("name"):
                        session.cookies.set(
                            c.get("name", ""), c.get("value", ""),
                            domain=c.get("domain") or None, path=c.get("path", "/"),
                        )
            except Exception:
                pass
        # Inject EZProxy cookies into requests session
        if not no_vpn and (config or {}).get("ezproxy_enabled"):
            for c in _load_ezproxy_cookies_list(config):
                if c.get("name"):
                    session.cookies.set(
                        c.get("name", ""), c.get("value", ""),
                        domain=c.get("domain") or None, path=c.get("path", "/"),
                    )
        play_cookies = load_all_scansci_cookies(config, no_vpn=no_vpn)

    # Always merge standalone cookies (cookies.json and login wizard profile)
    standalone_cookies = load_saved_cookies_standalone()
    if standalone_cookies:
        for c in standalone_cookies:
            if c.get("name"):
                session.cookies.set(
                    c.get("name", ""), c.get("value", ""),
                    domain=c.get("domain") or None, path=c.get("path", "/"),
                )
        play_cookies = merge_cookies(play_cookies, standalone_cookies)

    if cdp_target:
        try:
            live_cdp_c = extract_cdp_cookies(cdp_target)
            if live_cdp_c:
                print(f"  [CDP] Extracted {len(live_cdp_c)} live authenticated cookies from browser.")
                for c in live_cdp_c:
                    if c.get("name"):
                        session.cookies.set(
                            c.get("name", ""), c.get("value", ""),
                            domain=c.get("domain") or None, path=c.get("path", "/"),
                        )
                play_cookies = merge_cookies(play_cookies, live_cdp_c)
        except Exception:
            pass

    return session, play_cookies


# ── Tier A: Elsevier API Campus-IP ──────────────────────────────────────────

ELSEVIER_MIME_TO_EXT = {
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/vnd.ms-excel": "xls",
    "application/x-excel": "xls",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/msword": "doc",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.ms-powerpoint": "ppt",
    "application/pdf": "pdf",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
    "application/x-7z-compressed": "7z",
    "application/x-rar-compressed": "rar",
    "application/vnd.rar": "rar",
    "application/gzip": "gz",
    "application/x-gzip": "gz",
    "application/x-tar": "tar",
    "application/x-bzip2": "bz2",
    "application/x-xz": "xz",
    "text/csv": "csv",
    "application/csv": "csv",
    "text/tab-separated-values": "tsv",
    "text/plain": "txt",
    "application/json": "json",
    "application/xml": "xml",
    "text/xml": "xml",
    "chemical/x-cif": "cif",
    "application/x-hdf": "h5",
    "application/x-hdf5": "h5",
    "application/x-netcdf": "nc",
}


def _resolve_elsevier_ext(raw_ext, valid_exts):
    """Resolve single or multi-part extension (e.g. tar.gz, xlsx) against valid_exts."""
    if not raw_ext:
        return ""
    ext = raw_ext.lower().strip(".")
    if ext in valid_exts:
        return ext
    first_part = ext.split(".")[0]
    if first_part in valid_exts:
        return first_part
    return ""


def _mime_or_format_to_ext(fmt_str, valid_exts):
    """Map an Elsevier API @format or @mimetype string to a valid file extension without substring false positives."""
    if not fmt_str:
        return ""
    fmt = fmt_str.lower().split(";")[0].strip().lstrip(".")
    if fmt in valid_exts:
        return fmt
    if fmt in ELSEVIER_MIME_TO_EXT:
        mapped = ELSEVIER_MIME_TO_EXT[fmt]
        if mapped in valid_exts:
            return mapped
    for mime_key, mapped_ext in ELSEVIER_MIME_TO_EXT.items():
        if mime_key in fmt and mapped_ext in valid_exts:
            return mapped_ext
    # Check multi-character extension tokens bounded by non-alphanumeric delimiters
    for token in re.split(r"[^a-z0-9]+", fmt):
        if len(token) >= 2 and token in valid_exts:
            return token
    return ""


def _elsevier_api_get(api_url, headers, proxy=None, timeout=30):
    """Issue Elsevier API GET ignoring ambient env proxies, while preserving test mocks on requests.get."""
    if getattr(requests.get, "__module__", "") != "requests.api":
        kwargs = {"headers": headers, "timeout": timeout}
        if proxy:
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        return requests.get(api_url, **kwargs)
    api_session = configure_session_direct(requests.Session(), proxy=proxy)
    try:
        return api_session.get(api_url, headers=headers, timeout=timeout)
    finally:
        try:
            api_session.close()
        except Exception:
            pass


def _diagnose_elsevier_403(resp, has_proxy=False):
    """Return an actionable diagnostic message for Elsevier Retrieval API HTTP 403."""
    body = ""
    try:
        body = str(getattr(resp, "text", "") or "")
    except Exception:
        body = ""
    if "requestor configuration settings insufficient" in body.lower():
        if has_proxy:
            return (
                "HTTP 403 ('Requestor configuration settings insufficient') — "
                "proxy egress reached Elsevier, so this API key lacks institutional full-text "
                "enablement (contact institution Elsevier admin, or set ELSEVIER_INSTTOKEN)."
            )
        return (
            "HTTP 403 ('Requestor configuration settings insufficient') — "
            "egress IP is likely off-campus (set SCANSCI_PDF_PROXY / network_proxy or connect "
            "campus VPN), or the API key was not bound to an institutional account."
        )
    return "HTTP 403 — Access denied (API quota, entitlement, or IP not recognized)."


def try_elsevier_api_campus(doi, pii, output_dir, config):
    """
    On campus network (or via explicit campus egress proxy / insttoken), the
    Elsevier Article Retrieval API returns the full article XML/JSON. We parse
    it to extract the precise mmc file references (including correct extensions),
    then download directly from CDN.
    """
    campus_proxy = resolve_scansci_proxy(config, cli_proxy=(config or {}).get("_cli_proxy"))
    if not config.get("is_campus_network") and not config.get("elsevier_insttoken") and not campus_proxy:
        return [], set()

    api_key = config.get("elsevier_api_key", "")
    if not api_key:
        return [], set()

    print(f"\n[Tier A] Elsevier API campus-IP access (DOI/URL: {doi}) ...")
    t0 = time.time()

    headers = {
        "X-ELS-APIKey": api_key,
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    }
    insttoken = config.get("elsevier_insttoken", "")
    if insttoken:
        headers["X-ELS-InstToken"] = insttoken

    doi_clean = extract_doi(doi)
    if doi_clean:
        api_url = f"https://api.elsevier.com/content/article/doi/{doi_clean}"
    elif pii and (
        not doi
        or extract_pii_from_url(str(doi))
        or any(d in str(doi).lower() for d in ("sciencedirect.com", "elsevier.com", "cell.com", "thelancet.com"))
    ):
        api_url = f"https://api.elsevier.com/content/article/pii/{pii}"
    else:
        print("  [Tier A] Cannot extract DOI or Elsevier PII, skipping.")
        return [], set()

    try:
        resp = _elsevier_api_get(api_url, headers=headers, proxy=campus_proxy, timeout=30)
    except Exception as e:
        print(f"  [Tier A] API request failed: {e}")
        return [], set()

    if resp.status_code != 200:
        if resp.status_code == 401:
            print(f"  [Tier A] HTTP 401 — API key rejected (not on campus network?).")
        elif resp.status_code == 403:
            print(f"  [Tier A] {_diagnose_elsevier_403(resp, has_proxy=bool(campus_proxy))}")
        elif resp.status_code == 404:
            print(f"  [Tier A] HTTP 404 — Article not in API index yet.")
        else:
            print(f"  [Tier A] HTTP {resp.status_code}")
        return [], set()

    elapsed_api = time.time() - t0
    print(f"  API responded in {elapsed_api:.1f}s")

    try:
        data = resp.json()
        article = data.get("full-text-retrieval-response", {})
    except Exception:
        print("  [Tier A] Failed to parse API JSON response.")
        return [], set()

    core = article.get("coredata", {}) if isinstance(article.get("coredata"), dict) else {}
    if core:
        api_title = str(core.get("dc:title") or "").strip()
        if api_title:
            config["_last_api_title"] = api_title
        api_doi = extract_doi(str(core.get("prism:doi") or ""))
        if api_doi:
            config["_last_api_doi"] = api_doi

    if not pii:
        raw_pii = core.get("pii", "")
        pii = re.sub(r"[^A-Z0-9]", "", raw_pii, flags=re.IGNORECASE)
        if pii:
            print(f"  PII from API: {pii}")

    if not pii:
        print("  [Tier A] Cannot determine PII, skipping CDN download.")
        return [], set()

    original_text = article.get("originalText", "")
    if isinstance(original_text, dict):
        original_text = json.dumps(original_text)
    elif not isinstance(original_text, str):
        original_text = str(original_text)

    mmc_files = set()
    detected_mmcs = set()
    valid_exts = {e.lstrip('.') for e in DATA_EXTENSIONS} | {"pdf"}

    # 1. Parse text pattern mmc{N}.{ext} (including multi-part extensions like tar.gz)
    pattern = re.compile(r"mmc(\d+)\.([a-z0-9]+(?:\.[a-z0-9]+)?)", re.IGNORECASE)
    for m in pattern.finditer(original_text):
        num = m.group(1)
        ext = _resolve_elsevier_ext(m.group(2), valid_exts)
        if ext:
            mmc_files.add((int(num), ext))

    for m in re.finditer(r"(?:es)?mmc(\d+)", original_text, re.IGNORECASE):
        detected_mmcs.add(int(m.group(1)))

    # 2. Parse Elsevier API JSON 'objects' field
    objects = article.get("objects", {})
    obj_list = []
    if isinstance(objects, dict):
        obj_val = objects.get("object", [])
        obj_list = obj_val if isinstance(obj_val, list) else [obj_val]
    elif isinstance(objects, list):
        obj_list = objects

    for obj in obj_list:
        if isinstance(obj, dict):
            ref = str(obj.get("@ref", "") or obj.get("ref", "") or "")
            m_ref = re.search(r"(?:es)?mmc(\d+)(?:\.([a-z0-9]+(?:\.[a-z0-9]+)?))?", ref, re.IGNORECASE)
            if m_ref:
                num = int(m_ref.group(1))
                detected_mmcs.add(num)
                ext = _resolve_elsevier_ext(m_ref.group(2) or "", valid_exts)
                if not ext:
                    obj_url = str(obj.get("$", "") or obj.get("@href", "") or "")
                    m_url = re.search(r"mmc\d+\.([a-z0-9]+(?:\.[a-z0-9]+)?)", obj_url, re.IGNORECASE)
                    if m_url:
                        ext = _resolve_elsevier_ext(m_url.group(1), valid_exts)
                if not ext:
                    fmt = str(obj.get("@format", "") or obj.get("format", "") or obj.get("@mimetype", ""))
                    ext = _mime_or_format_to_ext(fmt, valid_exts)
                if ext and ext in valid_exts:
                    mmc_files.add((num, ext))

    # 3. Parse <ce:e-component> tags in originalText
    for ecomp in re.finditer(r'<ce:e-component[^>]*>(.*?)</ce:e-component>', original_text, re.DOTALL | re.IGNORECASE):
        comp_str = ecomp.group(0)
        for m in re.finditer(r'id=["\'](?:esmmc|mmc)(\d+)["\']', comp_str, re.IGNORECASE):
            detected_mmcs.add(int(m.group(1)))
        for m in re.finditer(r'mmc(\d+)\.([a-z0-9]+(?:\.[a-z0-9]+)?)', comp_str, re.IGNORECASE):
            num = int(m.group(1))
            ext = _resolve_elsevier_ext(m.group(2), valid_exts)
            if ext:
                mmc_files.add((num, ext))

    if not mmc_files:
        if detected_mmcs:
            print(f"  Found mmc references without extensions: {sorted(detected_mmcs)}")
            print(f"  Falling through to CDN brute-force for extension detection.")
        return [], detected_mmcs

    mmc_sorted = sorted(mmc_files)
    print(f"  Found {len(mmc_sorted)} supplement(s) from API: {['mmc'+str(n)+'.'+e for n,e in mmc_sorted]}")

    # Download from CDN
    found_files = []
    cdn_base = f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}"
    dl_session = configure_session_direct(requests.Session(), proxy=campus_proxy)
    dl_session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    manifest = load_download_manifest(output_dir)

    for num, ext in mmc_sorted:
        target_fname = f"mmc{num}.{ext}"
        url = f"{cdn_base}-{target_fname}"
        fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
        filepath = os.path.join(output_dir, fname)

        if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
            is_val, reason = validate_downloaded_file(filepath)
            if is_val:
                print(f"  [SKIP] {fname} (already exists)")
                found_files.append(filepath)
                continue
            # P1-F: garbage landed by an earlier run is removed, not
            # [SKIP]-counted; the download below then retries it.
            remove_invalid_existing_download(filepath, manifest, reason)

        print(f"  [API→CDN] {fname} ...", end=" ", flush=True)
        tmp_path = None
        try:
            dl_resp = dl_session.get(url, timeout=60, stream=True)
            if dl_resp.status_code == 200:
                cd = dl_resp.headers.get("content-disposition", "")
                cd_name = extract_filename_from_content_disposition(cd)
                if cd_name:
                    target_fname = sanitize_filename(cd_name)
                    fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
                    filepath = os.path.join(output_dir, fname)
                    if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                        is_val, reason = validate_downloaded_file(filepath)
                        if is_val:
                            print(f"[SKIP] {fname} (already exists)")
                            found_files.append(filepath)
                            continue
                        remove_invalid_existing_download(filepath, manifest, reason)

                # H9: stream to a same-directory temp file, validate it,
                # then commit with os.replace; the final path never holds
                # a partial file.
                os.makedirs(output_dir, exist_ok=True)
                tmp_path = temp_path_for(filepath)
                with open(tmp_path, "wb") as f:
                    for chunk in dl_resp.iter_content(chunk_size=8192):
                        if chunk:
                            f.write(chunk)

                is_val, reason = validate_downloaded_file(
                    tmp_path,
                    response_status=dl_resp.status_code,
                    headers=dl_resp.headers
                )
                if is_val:
                    commit_temp_file(tmp_path, filepath)
                    tmp_path = None
                    actual_size = os.path.getsize(filepath)
                    print(f"OK ({actual_size / 1024:.1f} KB) → {fname}")
                    record_manifest_entry(manifest, fname, url)
                    save_download_manifest(output_dir, manifest)
                    found_files.append(filepath)
                else:
                    print(f"FAIL ({single_line(reason)})")
            else:
                print(f"FAIL (HTTP {dl_resp.status_code})")
        except Exception as e:
            print(f"FAIL ({single_line(e)})")
        finally:
            discard_temp_file(tmp_path)

    total_time = time.time() - t0
    if found_files:
        print(f"  [Tier A] ✓ {len(found_files)} file(s) downloaded in {total_time:.1f}s (API + CDN).")
    else:
        print(f"  [Tier A] No files downloaded.")
    return found_files, detected_mmcs


# ── Tier A (Springer): Springer Nature Full Text API (TDM) for 10.1007 ───────

def try_springer_tdm_api(doi_or_url, config, proxy=None, deadline=None):
    """Query Springer Nature Full Text API (TDM) JATS XML for a 10.1007 DOI.

    Returns a SpringerTDMResult when a key and 10.1007 DOI are present, or None
    when skipped (missing key or non-10.1007 target).
    """
    api_key = str((config or {}).get("springer_api_key") or "").strip()
    if not api_key:
        return None
    springer_doi = extract_springer_1007_doi(doi_or_url)
    if not springer_doi:
        return None

    effective_proxy = proxy or resolve_scansci_proxy(config, cli_proxy=(config or {}).get("_cli_proxy"))
    req_timeout = 30.0
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return None
        req_timeout = max(3.0, min(30.0, rem))

    print(f"\n[Tier A: Springer TDM] Full Text API (JATS XML) for {springer_doi} ...")
    res = discover_springer_tdm(
        springer_doi,
        api_key=api_key,
        proxy=effective_proxy,
        timeout=req_timeout,
        source_url=str(doi_or_url or ""),
    )
    if not res.ok:
        print(f"  [Tier A: Springer TDM] {res.detail or format_springer_tdm_status_message(res)}")
        return res

    if res.doi:
        config["_last_api_doi"] = res.doi
    if res.title:
        config["_last_api_title"] = res.title

    if res.candidates:
        expanded = expand_repository_candidates(res.candidates, proxy=effective_proxy, browser_fetch=None)
        res.candidates = sort_candidates_by_priority(dedupe_candidates(expanded))

    print(
        f"  [Tier A: Springer TDM] Retrieved JATS XML in {res.elapsed_seconds:.1f}s "
        f"via {res.endpoint} ({len(res.candidates)} candidate(s))."
    )
    return res


def download_springer_tdm_candidates(candidates, output_dir, proxy=None, deadline=None):
    """Download Springer TDM candidates directly over HTTP/CDN without launching a browser.

    Supports automatic alternate CDN prefix fallback (art%3A <-> chp%3A) and WAF mirror
    routes (for repository candidates expanded from XML), with H9 temp-file staging and
    full content validation.

    Returns (downloaded_paths, succeeded_candidates, failed_candidates).
    """
    os.makedirs(output_dir, exist_ok=True)
    manifest = load_download_manifest(output_dir)
    dl_session = configure_session_direct(requests.Session(), proxy=proxy)
    dl_session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept": "*/*",
    })

    downloaded_paths = []
    succeeded = []
    failed = []
    t0 = time.time()

    try:
        for cand in candidates:
            if deadline is not None and time.monotonic() >= deadline:
                failed.append(cand)
                continue

            url = cand.url
            suggested_fname = cand.filename or extract_filename_from_url(url)
            fname = sanitize_filename(suggested_fname)
            fname = disambiguate_target_filename(output_dir, fname, url, manifest)
            filepath = os.path.join(output_dir, fname)
            cand_table_ids = sorted(getattr(cand, "covered_table_ids", ()) or ())

            # Resume check (exact URL or normalized URL already valid in manifest)
            if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                is_val, reason = validate_downloaded_file(filepath)
                if is_val:
                    print(f"  [SKIP] {fname} (already exists)")
                    downloaded_paths.append(filepath)
                    succeeded.append(cand)
                    continue
                remove_invalid_existing_download(filepath, manifest, reason)

            routes = [(url, proxy)]
            alt_cdn = (cand.extra_info or {}).get("alt_cdn_url")
            if alt_cdn and alt_cdn != url:
                routes.append((alt_cdn, proxy))
            for r_url, r_px in iter_download_fallback_routes(url, proxy=proxy):
                if all(existing_u != r_url for existing_u, _ in routes):
                    routes.append((r_url, r_px))

            print(f"  [TDM→CDN] {fname} ...", end=" ", flush=True)
            ok_path = None
            last_reason = ""

            for attempt_url, attempt_proxy in routes:
                if deadline is not None and time.monotonic() >= deadline:
                    last_reason = "phase deadline reached"
                    break
                tmp_path = None
                try:
                    req_tmo = 60.0
                    if deadline is not None:
                        req_tmo = max(2.0, min(60.0, deadline - time.monotonic()))
                    req_kw = {"timeout": req_tmo, "stream": True}
                    if cand.source_url:
                        req_kw["headers"] = {"Referer": cand.source_url}
                    if attempt_proxy and attempt_proxy != proxy:
                        req_kw["proxies"] = {"http": attempt_proxy, "https": attempt_proxy}
                    dl_resp = dl_session.get(attempt_url, **req_kw)
                    if dl_resp.status_code != 200:
                        last_reason = f"HTTP {dl_resp.status_code}"
                        continue

                    hdr = {k.lower(): v for k, v in (dl_resp.headers or {}).items()}
                    cd_name = extract_filename_from_content_disposition(hdr.get("content-disposition", ""))
                    target_fname = fname
                    target_path = filepath
                    if cd_name:
                        target_fname = disambiguate_target_filename(
                            output_dir, sanitize_filename(cd_name), attempt_url, manifest
                        )
                        target_path = os.path.join(output_dir, target_fname)

                    first_chunk = b""
                    tmp_path = temp_path_for(target_path)
                    with open(tmp_path, "wb") as f:
                        for chunk in dl_resp.iter_content(chunk_size=8192):
                            if chunk:
                                if not first_chunk:
                                    first_chunk = chunk
                                f.write(chunk)

                    if "." not in target_fname or target_fname.endswith(".bin"):
                        inferred = infer_file_extension(first_chunk, hdr.get("content-type", ""))
                        if inferred:
                            base = target_fname[:-4] if target_fname.endswith(".bin") else target_fname
                            target_fname = disambiguate_target_filename(
                                output_dir, f"{base}{inferred}", attempt_url, manifest
                            )
                            target_path = os.path.join(output_dir, target_fname)
                            new_tmp = temp_path_for(target_path)
                            os.replace(tmp_path, new_tmp)
                            tmp_path = new_tmp

                    is_val, reason = validate_downloaded_file(
                        tmp_path,
                        response_status=dl_resp.status_code,
                        headers=dl_resp.headers,
                    )
                    if is_val:
                        commit_temp_file(tmp_path, target_path)
                        tmp_path = None
                        actual_size = os.path.getsize(target_path)
                        print(f"OK ({actual_size / 1024:.1f} KB) → {target_fname}")
                        record_manifest_entry(
                            manifest,
                            target_fname,
                            attempt_url,
                            source_url=cand.source_url or "",
                            table_ids=cand_table_ids,
                        )
                        save_download_manifest(output_dir, manifest)
                        ok_path = target_path
                        break
                    last_reason = f"validation: {reason}"
                except Exception as exc:
                    last_reason = single_line(exc)
                finally:
                    discard_temp_file(tmp_path)

            if ok_path:
                downloaded_paths.append(ok_path)
                succeeded.append(cand)
            else:
                print(f"FAIL ({single_line(last_reason or 'download failed')})")
                failed.append(cand)
    finally:
        try:
            dl_session.close()
        except Exception:
            pass

    elapsed = time.time() - t0
    if downloaded_paths:
        print(
            f"  [Tier A: Springer TDM] ✓ {len(downloaded_paths)}/{len(candidates)} "
            f"file(s) downloaded in {elapsed:.1f}s (TDM API + CDN, no browser)."
        )
    return downloaded_paths, succeeded, failed


# ── Tier 0: Elsevier CDN Brute-Force ────────────────────────────────────────

def try_elsevier_cdn_brute_force(
    pii,
    output_dir,
    max_mmc=25,
    max_consecutive_misses=4,
    known_mmcs=None,
    max_head_retries=2,
    deadline=None,
):
    """
    Elsevier hosts supplement files on a public CDN at:
      https://ars.els-cdn.com/content/image/1-s2.0-{PII}-mmc{N}.{ext}
    No authentication is required. Tracks probe diagnostics and does not
    discard small files under 1 KB.
    Probes sequential MMC numbers, handles gaps without redundant requests,
    and directly targets known MMC numbers beyond default limits.

    H2 failure classification: only a definitive miss (404, or another
    non-transient 4xx for every probed extension) counts toward
    consecutive misses. 429 / 403 / 5xx / timeouts / connection errors are
    transient: they are retried with exponential backoff (up to
    max_head_retries retries, respecting any Retry-After header) and, if
    still unresolved, leave the MMC as "unknown" -- neither a hit nor a
    miss -- so a rate-limited CDN can no longer stop the scan early.
    """
    if not pii:
        return []

    base = f"https://ars.els-cdn.com/content/image/1-s2.0-{pii}"
    # H2: extensions come from supp_finder.DATA_EXTENSIONS (the same source
    # Tier A uses), plus .pdf which Tier 0 historically probed. Composite
    # extensions such as .tar.gz are kept whole ("tar.gz") so the probe URL
    # becomes ...-mmcN.tar.gz, not ...-mmcN.tar. Deterministic order:
    # common supplement formats first, then the rest alphabetically.
    _tier0_priority = ("xlsx", "xls", "csv", "docx", "doc", "pdf", "zip", "pptx", "txt")
    _all_exts = {e.lstrip(".") for e in DATA_EXTENSIONS} | {"pdf"}
    exts = [e for e in _tier0_priority if e in _all_exts]
    exts += sorted(_all_exts - set(exts))
    found_files = []
    probed_mmcs = set()
    manifest = load_download_manifest(output_dir)

    known_set = set(known_mmcs) if known_mmcs else set()
    valid_known = {int(m) for m in known_set if isinstance(m, (int, str)) and str(m).isdigit() and 1 <= int(m) <= 999}

    print(f"\n[Tier 0] Scanning Elsevier CDN for PII={pii} (max={max_mmc}, max_misses={max_consecutive_misses}) ...")
    session = configure_session_direct(requests.Session())
    try:
        from requests.adapters import HTTPAdapter
        _adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        session.mount("https://", _adapter)
        session.mount("http://", _adapter)
    except Exception:
        pass
    session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})

    def _retry_delay(headers, attempt):
        """Backoff before retry number *attempt* (1-based). A Retry-After
        header (seconds) wins over the exponential default; capped at 30s."""
        raw = None
        try:
            raw = {k.lower(): v for k, v in (headers or {}).items()}.get("retry-after")
        except Exception:
            raw = None
        if raw is not None:
            try:
                delay = float(raw)
                if delay >= 0:
                    return min(delay, 30.0)
            except (TypeError, ValueError):
                pass
        return min(0.5 * (2 ** (attempt - 1)), 8.0)

    def _check_ext(ext, mmc_num):
        """HEAD-probe one extension of one MMC number. Returns
        (ext, url, size, outcome) where outcome is "hit" (200), "miss"
        (404 / other non-transient 4xx) or "transient" (429 / 403 / 5xx /
        timeout / connection error still unresolved after
        max_head_retries retries)."""
        url = f"{base}-mmc{mmc_num}.{ext}"
        headers = {}
        for attempt in range(max_head_retries + 1):
            if deadline is not None and time.monotonic() >= deadline:
                return ext, url, None, "transient"
            head_timeout = 5.0
            if deadline is not None:
                head_timeout = max(0.5, min(5.0, deadline - time.monotonic()))
            try:
                resp = session.head(url, timeout=head_timeout, allow_redirects=True)
            except Exception:
                outcome = "transient"
            else:
                headers = resp.headers or {}
                code = resp.status_code
                if code == 200:
                    size = int(resp.headers.get("content-length", 0))
                    return ext, url, size, "hit"
                if code == 404:
                    return ext, url, None, "miss"
                if code in (403, 429) or code >= 500:
                    outcome = "transient"
                else:
                    return ext, url, None, "miss"
            if attempt < max_head_retries:
                delay = _retry_delay(headers, attempt + 1)
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return ext, url, None, "transient"
                    delay = min(delay, rem)
                time.sleep(delay)
        return ext, url, None, "transient"

    def _probe_single_mmc(i: int) -> str:
        """Probe one MMC number. Returns "hit", "miss" or "unknown".
        "unknown" means at least one extension stayed transient with no
        hit: the file may exist, so the caller must not count it as a miss.
        """
        probed_mmcs.add(i)
        found_any = False

        # Probe all candidate extensions concurrently
        with ThreadPoolExecutor(max_workers=min(len(exts), 16)) as executor:
            future_to_ext = {executor.submit(_check_ext, ext, i): ext for ext in exts}
            results = []
            for future in as_completed(future_to_ext):
                results.append(future.result())

        hits = [(ext, url, size) for ext, url, size, outcome in results if outcome == "hit"]
        saw_transient = any(outcome == "transient" for *_, outcome in results)

        # Sort hits by order of exts list for deterministic behavior
        hits.sort(key=lambda x: exts.index(x[0]))

        for ext, url, size in hits:
            target_fname = f"mmc{i}.{ext}"
            fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
            filepath = os.path.join(output_dir, fname)

            if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                is_val, reason = validate_downloaded_file(filepath)
                if is_val:
                    print(f"  [SKIP] {fname} (already exists)")
                    found_files.append(filepath)
                    found_any = True
                    continue
                # P1-F: garbage landed by an earlier run is removed, not
                # [SKIP]-counted; the download below then retries it.
                remove_invalid_existing_download(filepath, manifest, reason)

            # Download the file (H9: temp file -> validate -> os.replace)
            print(f"  [CDN]  mmc{i}.{ext} ({size / 1024:.1f} KB) ...", end=" ", flush=True)
            tmp_path = None
            try:
                dl_timeout = 30.0 if deadline is None else max(1.0, min(30.0, deadline - time.monotonic()))
                dl_resp = session.get(url, timeout=dl_timeout, stream=True)
                if dl_resp.status_code == 200:
                    cd = dl_resp.headers.get("content-disposition", "")
                    cd_name = extract_filename_from_content_disposition(cd)
                    if cd_name:
                        target_fname = sanitize_filename(cd_name)
                        fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
                        filepath = os.path.join(output_dir, fname)
                        if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                            is_val, reason = validate_downloaded_file(filepath)
                            if is_val:
                                print(f"[SKIP] {fname} (already exists)")
                                found_files.append(filepath)
                                found_any = True
                                continue
                            remove_invalid_existing_download(filepath, manifest, reason)

                    os.makedirs(output_dir, exist_ok=True)
                    tmp_path = temp_path_for(filepath)
                    with open(tmp_path, "wb") as f:
                        for chunk in dl_resp.iter_content(chunk_size=8192):
                            if chunk:
                                f.write(chunk)

                    is_val, reason = validate_downloaded_file(
                        tmp_path,
                        response_status=dl_resp.status_code,
                        headers=dl_resp.headers
                    )
                    if is_val:
                        commit_temp_file(tmp_path, filepath)
                        tmp_path = None
                        actual_size = os.path.getsize(filepath)
                        print(f"OK ({actual_size / 1024:.1f} KB) → {fname}")
                        record_manifest_entry(manifest, fname, url)
                        save_download_manifest(output_dir, manifest)
                        found_files.append(filepath)
                        found_any = True
                    else:
                        print(f"FAIL ({single_line(reason)})")
                else:
                    print(f"FAIL (HTTP {dl_resp.status_code})")
            except Exception as e:
                print(f"FAIL ({single_line(e)})")
            finally:
                discard_temp_file(tmp_path)
        # A HEAD hit means the file exists even if the follow-up GET
        # download itself failed, so it still counts as a hit (not a miss).
        if found_any or hits:
            return "hit"
        if saw_transient:
            return "unknown"
        return "miss"

    # Phase 1: Sequential scan from 1 up to max_mmc. Only consecutive
    # "miss" outcomes stop the scan; "unknown" (transient) outcomes leave
    # the counter untouched, and a "hit" resets it.
    consecutive_misses = 0
    scanned_count = 0
    stop_reason = ""

    for i in range(1, max_mmc + 1):
        if deadline is not None and time.monotonic() >= deadline:
            stop_reason = "deadline reached"
            break
        scanned_count = i
        outcome = _probe_single_mmc(i)
        if outcome == "hit":
            consecutive_misses = 0
        elif outcome == "miss":
            consecutive_misses += 1
            if consecutive_misses >= max_consecutive_misses:
                stop_reason = f"{max_consecutive_misses} consecutive misses after mmc{i}"
                break

    if not stop_reason:
        stop_reason = f"reached scan limit (max_mmc={max_mmc})"

    # Phase 2: Probe any known MMCs that weren't reached or were skipped
    remaining_known = sorted(k for k in valid_known if k not in probed_mmcs)
    for k in remaining_known:
        if deadline is not None and time.monotonic() >= deadline:
            break
        if k in probed_mmcs:
            continue
        print(f"  [Tier 0] Probing known MMC mmc{k} ...")
        outcome = _probe_single_mmc(k)
        if outcome == "hit":
            follow_misses = 0
            follow_unknowns = 0
            cur = k + 1
            while follow_misses < max_consecutive_misses and cur <= 999:
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if cur in probed_mmcs:
                    break
                follow_outcome = _probe_single_mmc(cur)
                if follow_outcome == "hit":
                    follow_misses = 0
                    follow_unknowns = 0
                elif follow_outcome == "miss":
                    follow_misses += 1
                else:
                    # Unknown: do not count as a miss, but stop following
                    # after that many in a row so a persistently
                    # rate-limited CDN cannot drag the scan out to mmc999.
                    follow_unknowns += 1
                    if follow_unknowns >= max_consecutive_misses:
                        break
                cur += 1

    total_probed = len(probed_mmcs)
    print(f"  [Tier 0 Diagnostic] Probed mmc1..mmc{scanned_count} ({total_probed} total, limit: {max_mmc}). Hits: {len(found_files)}. Stopped: {stop_reason}.")
    if found_files:
        # P1-F: confirm every Tier 0 hit on its own line -- file name,
        # size and validation result -- so a Tier 0 success is visible
        # instead of only a bare count (#47's 3 mmc files were
        # invisible). A file that no longer validates is dropped and
        # deleted, never counted as a success.
        confirmed = []
        for _path in found_files:
            _name = os.path.basename(_path)
            try:
                _size_kb = os.path.getsize(_path) / 1024
            except OSError:
                _size_kb = None
            _is_val, _val_reason = validate_downloaded_file(_path)
            if not _is_val:
                print(f"  [Tier 0] \u2717 {_name} failed re-validation ({single_line(_val_reason)}); discarding.")
                try:
                    os.remove(_path)
                except OSError:
                    pass
                continue
            _size_txt = f"{_size_kb:.1f} KB" if _size_kb is not None else "size unknown"
            print(f"  [Tier 0] \u2713 {_name} ({_size_txt}, validated: {single_line(_val_reason)})")
            confirmed.append(_path)
        found_files = confirmed
        if found_files:
            print(f"  [Tier 0] Downloaded {len(found_files)} file(s) via CDN (validated).")
        else:
            print(f"  [Tier 0] No files found on CDN.")
    else:
        print(f"  [Tier 0] No files found on CDN.")
    return found_files


# ── Tier 1/2: Page Scrape + Link Download ────────────────────────────────────

def is_html_file(filepath):
    is_valid, _ = validate_downloaded_file(filepath)
    return not is_valid


MMC_NUM_REGEX = re.compile(r"(?:^|[^a-z0-9])(?:es)?mmc[-_\s]?([1-9]\d{0,2})(?=$|[^0-9])", re.IGNORECASE)


def download_file(cand_or_url, output_dir, session=None, cookies=None, bsk_session=None, referer=None, bsk_runtime=None, proxy=None, tunnel_tracker=None, stealth_session_holder=None, deadline=None, error_out=None, headful: bool = False, real_chrome: bool = False, profile_dir=None, persistent_profile: bool = True):
    """Download a single file, trying requests, Scrapling, and authenticated BrowserSkill session.

    P1-D: ``proxy`` (``http://[user:pass@]host:port``, same syntax as
    journal_downloader.py --proxy) is passed to the browser download path
    (Method 3, StealthySession) as a Playwright proxy dict; ``tunnel_tracker``
    (default: the run-shared tracker) fast-fails the browser path for a
    host whose tunnel failures reached the threshold.
    """
    if isinstance(cand_or_url, Candidate):
        url = cand_or_url.url
        suggested_fname = cand_or_url.filename
        referer = cand_or_url.source_url or referer
        selector = cand_or_url.extra_info.get("browser_selector")
        if selector:
            if bsk_session is None and not (bsk_runtime and bsk_runtime.enabled):
                msg = f"Browser session required: {cand_or_url.link_text}"
                if error_out is not None:
                    error_out["reason"] = msg
                print(f"  [Unresolved] {msg}")
                return None
            manifest = load_download_manifest(output_dir)
            name = disambiguate_target_filename(output_dir, suggested_fname, url, manifest)
            path = os.path.join(output_dir, name)
            result = download_file_via_browserskill(selector, path, session=bsk_session, runtime=bsk_runtime, referer=referer, verify_control=True)
            if result:
                record_manifest_entry(manifest, name, url, source_url=referer or "", table_ids=sorted(cand_or_url.covered_table_ids))
                save_download_manifest(output_dir, manifest)
                return ensure_inferred_extension_on_disk(path, output_dir, url, manifest=manifest)
            if error_out is not None:
                error_out["reason"] = f"BrowserSkill download failed for selector: {selector}"
            return None
    else:
        url = cand_or_url
        suggested_fname = ""

    # P1-D: resolve the tunnel breaker (explicit tracker wins, else the
    # run-shared one) before any browser attempt is made.
    tracker = tunnel_tracker if tunnel_tracker is not None else _TUNNEL_TRACKER

    # Table ids the candidate is known to cover (H6), for the manifest record.
    cand_table_ids = sorted(getattr(cand_or_url, "covered_table_ids", ()) or ()) if isinstance(cand_or_url, Candidate) else []

    os.makedirs(output_dir, exist_ok=True)
    manifest = load_download_manifest(output_dir)
    fname = suggested_fname or extract_filename_from_url(url)
    fname = sanitize_filename(fname)
    fname = disambiguate_target_filename(output_dir, fname, url, manifest)
    filepath = os.path.join(output_dir, fname)

    if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
        is_val, reason = validate_downloaded_file(filepath)
        if is_val:
            print(f"  [SKIP] {fname} (already exists)")
            return filepath
        # P1-F: garbage landed by an earlier run is removed, not
        # [SKIP]-counted as a success; the download below retries it.
        remove_invalid_existing_download(filepath, manifest, reason)

    norm_target_url = _normalize_url_for_dedup(url.split("#")[0].strip()) if url else ""
    if norm_target_url:
        for m_fname, m_entry in list(manifest.items()):
            m_url = manifest_entry_url(m_entry)
            if not m_url or _normalize_url_for_dedup(m_url.split("#")[0].strip()) != norm_target_url:
                continue
            m_path = os.path.join(output_dir, m_fname)
            if os.path.exists(m_path):
                is_val, reason = validate_downloaded_file(m_path)
                if is_val:
                    print(f"  [SKIP] {m_fname} (already exists)")
                    return m_path
                remove_invalid_existing_download(m_path, manifest, reason)

    print(f"  [FETCH] {fname} ...", end=" ", flush=True)
    last_error = ""  # P1 (50-paper test, Cause G): keep the last failure reason for the final FAIL line

    # Method 1: requests (with cookies; TLS verify follows session config)
    # H9: stream to a same-directory temp file, validate it, then commit
    # with os.replace; the final path never holds a partial file, and a
    # failure only ever discards the temp file.
    if session or (isinstance(cand_or_url, Candidate) and cand_or_url.extra_info.get("http_method") == "POST"):
        tmp_path = None
        try:
            sess_obj = session or configure_session_direct(requests.Session(), proxy=proxy)
            _sess_verify = getattr(sess_obj, "verify", True)
            if not isinstance(_sess_verify, bool):
                _sess_verify = True
            req_headers = {"Referer": referer} if referer else {}
            if not session:
                req_headers["User-Agent"] = (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                )
            if isinstance(cand_or_url, Candidate) and cand_or_url.extra_info.get("http_method") == "POST":
                post_url = cand_or_url.extra_info.get("post_url") or url
                post_data = cand_or_url.extra_info.get("post_data") or {}
                check_url = cand_or_url.extra_info.get("check_url")
                if check_url:
                    try:
                        sess_obj.post(check_url, timeout=15, verify=_sess_verify, headers=req_headers)
                    except Exception:
                        pass
                resp = sess_obj.post(post_url, data=post_data, timeout=30, stream=True, verify=_sess_verify, headers=req_headers)
            else:
                resp = sess_obj.get(url, timeout=30, stream=True, verify=_sess_verify, headers=req_headers)
            if resp.status_code < 400:
                hdr = {k.lower(): v for k, v in resp.headers.items()}
                cd = hdr.get("content-disposition", "")
                cd_name = extract_filename_from_content_disposition(cd)
                if cd_name:
                    target_fname = sanitize_filename(cd_name)
                    fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
                    filepath = os.path.join(output_dir, fname)
                    if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                        is_val, reason = validate_downloaded_file(filepath)
                        if is_val:
                            print(f"[SKIP] {fname} (already exists)")
                            return filepath
                        remove_invalid_existing_download(filepath, manifest, reason)

                first_chunk = b""
                tmp_path = temp_path_for(filepath)
                with open(tmp_path, "wb") as f:
                    for chunk in resp.iter_content(chunk_size=8192):
                        if chunk:
                            if not first_chunk:
                                first_chunk = chunk
                            f.write(chunk)

                if "." not in fname or fname.endswith(".bin"):
                    inferred = infer_file_extension(first_chunk, hdr.get("content-type", ""))
                    if inferred:
                        base = fname[:-4] if fname.endswith(".bin") else fname
                        fname = disambiguate_target_filename(output_dir, f"{base}{inferred}", url, manifest)
                        filepath = os.path.join(output_dir, fname)
                        # Re-home the staged file under the inferred
                        # extension so validation sees the real extension.
                        new_tmp = temp_path_for(filepath)
                        os.replace(tmp_path, new_tmp)
                        tmp_path = new_tmp

                is_val, reason = validate_downloaded_file(
                    tmp_path,
                    response_status=resp.status_code,
                    headers=resp.headers
                )
                if is_val:
                    if "HTML table attachment" in reason and (filepath.endswith(".bin") or not os.path.splitext(filepath)[1]):
                        base_html = filepath[:-4] if filepath.endswith(".bin") else filepath
                        html_name = disambiguate_target_filename(output_dir, os.path.basename(base_html) + ".html", url, manifest)
                        if filepath != os.path.join(output_dir, html_name):
                            filepath = os.path.join(output_dir, html_name)
                            fname = html_name
                    commit_temp_file(tmp_path, filepath)
                    tmp_path = None
                    record_manifest_entry(manifest, fname, url, source_url=referer or "", table_ids=cand_table_ids)
                    save_download_manifest(output_dir, manifest)
                    size_kb = os.path.getsize(filepath) / 1024
                    print(f"OK ({size_kb:.1f} KB - {reason})")
                    return filepath
                else:
                    # P1-F: a validation rejection is a failure reason,
                    # not a silent fall-through -- otherwise the final
                    # FAIL line comes out bare with the reason lost.
                    last_error = f"validation: {reason}"
        except Exception as e:
            last_error = f"requests: {e}"
        finally:
            discard_temp_file(tmp_path)

    # Method 2: Scrapling Fetcher (basic HTTP client)
    # H9: chunked write to a temp file, validate, then os.replace.
    if HAS_SCRAPLING:
        tmp_path = None
        try:
            sc_args = {"headers": {"Referer": referer}} if referer else {}
            if cookies:
                sc_args["cookies"] = cookies_to_dict(cookies, url)
            resp = Fetcher.get(url, stealthy_headers=True, timeout=30, **sc_args)
            if resp.status < 400 and resp.body:
                hdr = {k.lower(): v for k, v in (resp.headers or {}).items()}
                cd = hdr.get("content-disposition", "")
                cd_name = extract_filename_from_content_disposition(cd)
                if cd_name:
                    target_fname = sanitize_filename(cd_name)
                    fname = disambiguate_target_filename(output_dir, target_fname, url, manifest)
                    filepath = os.path.join(output_dir, fname)
                    if os.path.exists(filepath) and manifest_entry_url(manifest.get(fname)) == url:
                        is_val, reason = validate_downloaded_file(filepath)
                        if is_val:
                            print(f"[SKIP] {fname} (already exists)")
                            return filepath
                        remove_invalid_existing_download(filepath, manifest, reason)

                if "." not in fname or fname.endswith(".bin"):
                    inferred = infer_file_extension(resp.body, hdr.get("content-type", ""))
                    if inferred:
                        base = fname[:-4] if fname.endswith(".bin") else fname
                        fname = disambiguate_target_filename(output_dir, f"{base}{inferred}", url, manifest)
                        filepath = os.path.join(output_dir, fname)

                tmp_path = temp_path_for(filepath)
                write_bytes_chunked(tmp_path, resp.body)
                is_val, reason = validate_downloaded_file(
                    tmp_path,
                    content_bytes=resp.body,
                    response_status=resp.status,
                    headers=resp.headers
                )
                if is_val:
                    if "HTML table attachment" in reason and (filepath.endswith(".bin") or not os.path.splitext(filepath)[1]):
                        base_html = filepath[:-4] if filepath.endswith(".bin") else filepath
                        html_name = disambiguate_target_filename(output_dir, os.path.basename(base_html) + ".html", url, manifest)
                        if filepath != os.path.join(output_dir, html_name):
                            filepath = os.path.join(output_dir, html_name)
                            fname = html_name
                    commit_temp_file(tmp_path, filepath)
                    tmp_path = None
                    record_manifest_entry(manifest, fname, url, source_url=referer or "", table_ids=cand_table_ids)
                    save_download_manifest(output_dir, manifest)
                    size_kb = len(resp.body) / 1024
                    print(f"OK (via Scrapling, {size_kb:.1f} KB - {reason})")
                    return filepath
                else:
                    # P1-F: keep the validation reason for the final FAIL line.
                    last_error = f"validation: {reason}"
        except Exception as e:
            last_error = f"scrapling: {e}"
        finally:
            discard_temp_file(tmp_path)

    # Reuse the opted-in authenticated session before a standalone browser.
    if bsk_session is not None or (bsk_runtime is not None and bsk_runtime.enabled):
        result = download_file_via_browserskill(
            url, filepath, session=bsk_session, referer=referer, runtime=bsk_runtime
        )
        if result:
            filepath = ensure_inferred_extension_on_disk(
                filepath, output_dir, url, manifest=manifest
            )
            fname = os.path.basename(filepath)
            record_manifest_entry(manifest, fname, url, source_url=referer or "", table_ids=cand_table_ids)
            save_download_manifest(output_dir, manifest)
            print(f"OK (via BrowserSkill, {os.path.getsize(filepath) / 1024:.1f} KB)")
            return filepath

    # Method 3: Scrapling StealthySession + Playwright sync download fallback
    # H9: the browser download lands in a temp file, is validated, then
    # committed with os.replace; a failure only discards the temp file.
    # P1-D: skip the browser entirely once this host's tunnel failures
    # tripped the breaker -- launching another StealthySession per
    # candidate would burn the time budget on a dead tunnel. The curl
    # fallback below still runs directly (unless --proxy is specified).
    if HAS_SCRAPLING and tracker.is_tripped(url):
        if tracker.take_skip_notice(url):
            print(f"  [Tunnel] {TUNNEL_FAST_FAIL_MESSAGE}: {tunnel_failure_host(url)} "
                  f"(连续 {tracker.consecutive_failures(url)} 次 {TUNNEL_ERROR_MARKER})，跳过浏览器下载尝试。")
        last_error = f"browser: tunnel failure fast-fail for {tunnel_failure_host(url)}"
    elif HAS_SCRAPLING and (deadline is None or time.monotonic() < deadline):
        tmp_path = None
        owns_session = stealth_session_holder is None
        session_stealth = None
        acquired_profile = None
        page = None
        try:
            from scrapling.fetchers import StealthySession
            # P1-D: Playwright proxy dict (same --proxy syntax as
            # journal_downloader.py); omitted entirely when no proxy.
            timeout_ms = 30000
            if deadline is not None:
                rem_ms = int((deadline - time.monotonic()) * 1000)
                if rem_ms <= 0:
                    raise TimeoutError("Phase deadline reached before browser download")
                timeout_ms = max(1000, min(30000, rem_ms))
            _stealth_kwargs = {
                "headless": not headful,
                "solve_cloudflare": True,
                "network_idle": False,
                # Scrapling 0.5.4 defaults load_dom=False
                # (domcontentloaded only); pin True so
                # late-injected supplementary links are not
                # silently missed.
                "load_dom": True,
                "timeout": timeout_ms,
            }
            if real_chrome:
                _stealth_kwargs["real_chrome"] = True
            _proxy_cfg = playwright_proxy_config(proxy)
            if _proxy_cfg is not None:
                _stealth_kwargs["proxy"] = _proxy_cfg
            # P1 round-3 minor (a): the MITM proxy's CA trust rides on
            # every fresh StealthySession context, not just the first
            # fetch -- proxy mode only; no proxy means no trust keys.
            _stealth_kwargs.update(proxy_browser_trust_kwargs(proxy))
            if not owns_session and stealth_session_holder.get("session") is not None:
                session_stealth = stealth_session_holder["session"]
                acquired_profile = stealth_session_holder.get("profile_dir")
                context = session_stealth.context
            else:
                session_stealth, acquired_profile = start_managed_stealthy_session(
                    StealthySession,
                    _stealth_kwargs,
                    profile_dir=profile_dir,
                    persistent_profile=persistent_profile,
                    use_context_manager=False,
                )
                context = session_stealth.context
                if cookies:
                    normalized_c = normalize_playwright_cookies(cookies, default_url=url)
                    if normalized_c:
                        try:
                            context.add_cookies(normalized_c)
                        except Exception:
                            pass
                if not owns_session:
                    stealth_session_holder["session"] = session_stealth
                    stealth_session_holder["profile_dir"] = acquired_profile
            page = context.new_page()
            try:
                page.set_default_timeout(timeout_ms)
            except Exception:
                pass

            parsed = urlparse(url)
            base_url = f"{parsed.scheme}://{parsed.netloc}/"
            if owns_session or not stealth_session_holder.get("visited_origins") or base_url not in stealth_session_holder["visited_origins"]:
                try:
                    page.goto(base_url, wait_until="commit", timeout=min(10000, timeout_ms))
                    if not owns_session:
                        stealth_session_holder.setdefault("visited_origins", set()).add(base_url)
                except Exception:
                    pass

            dl_timeout_ms = min(15000, timeout_ms)
            if deadline is not None:
                rem_ms = int((deadline - time.monotonic()) * 1000)
                if rem_ms <= 0:
                    raise TimeoutError("Phase deadline reached before browser request")
                dl_timeout_ms = min(dl_timeout_ms, max(500, rem_ms))
            pw_req_ok = False
            _pw_ct = ""
            if getattr(context, "request", None) is not None:
                tmp_path = temp_path_for(filepath)
                pw_req_ok, _pw_ct = download_via_playwright_request(
                    context,
                    url,
                    tmp_path,
                    headers={"Referer": referer} if referer else None,
                    timeout_ms=dl_timeout_ms,
                )
                if pw_req_ok and os.path.exists(tmp_path):
                    _pw_valid, _ = validate_downloaded_file(
                        tmp_path, headers={"content-type": _pw_ct} if _pw_ct else None
                    )
                    if not _pw_valid:
                        discard_temp_file(tmp_path)
                        tmp_path = None
                        pw_req_ok = False

            if not pw_req_ok:
                if deadline is not None:
                    rem_ms = int((deadline - time.monotonic()) * 1000)
                    if rem_ms <= 0:
                        raise TimeoutError("Phase deadline reached before browser download")
                    timeout_ms = min(timeout_ms, rem_ms)
                with page.expect_download(timeout=10000 if deadline is None else min(10000, timeout_ms)) as download_info:
                    try:
                        page.goto(url, wait_until="commit", timeout=timeout_ms)
                    except Exception as e:
                        if "Download is starting" not in str(e):
                            raise
                download = download_info.value
                if hasattr(download, "suggested_filename") and download.suggested_filename:
                    real_name = sanitize_filename(download.suggested_filename)
                    fname = disambiguate_target_filename(output_dir, real_name, url, manifest)
                    filepath = os.path.join(output_dir, fname)
                tmp_path = temp_path_for(filepath)
                download.save_as(tmp_path)
            if owns_session:
                close_managed_stealthy_session(
                    session_stealth,
                    profile_dir=acquired_profile,
                    use_context_manager=False,
                )
                session_stealth = None
                acquired_profile = None
            else:
                try:
                    page.close()
                except Exception:
                    pass
                page = None

            # Re-home under the inferred extension (if any) so validation
            # sees the real extension, as in Method 1.
            if "." not in fname or fname.endswith(".bin"):
                with open(tmp_path, "rb") as _head_f:
                    _head = _head_f.read(8192)
                _inferred = infer_file_extension(_head, "")
                if _inferred:
                    _base = fname[:-4] if fname.endswith(".bin") else fname
                    fname = disambiguate_target_filename(output_dir, f"{_base}{_inferred}", url, manifest)
                    filepath = os.path.join(output_dir, fname)
                    _new_tmp = temp_path_for(filepath)
                    os.replace(tmp_path, _new_tmp)
                    tmp_path = _new_tmp

            is_val, reason = validate_downloaded_file(
                tmp_path,
                headers={"content-type": _pw_ct} if (pw_req_ok and _pw_ct) else None,
            )
            if is_val:
                commit_temp_file(tmp_path, filepath)
                tmp_path = None
                filepath = ensure_inferred_extension_on_disk(
                    filepath, output_dir, url, manifest=manifest
                )
                fname = os.path.basename(filepath)
                if "HTML table attachment" in reason and (filepath.endswith(".bin") or not os.path.splitext(filepath)[1]):
                    base_html = filepath[:-4] if filepath.endswith(".bin") else filepath
                    html_name = disambiguate_target_filename(output_dir, os.path.basename(base_html) + ".html", url, manifest)
                    new_path = os.path.join(output_dir, html_name)
                    if filepath != new_path:
                        os.replace(filepath, new_path)
                        filepath = new_path
                        fname = html_name
                record_manifest_entry(manifest, fname, url, source_url=referer or "", table_ids=cand_table_ids)
                save_download_manifest(output_dir, manifest)
                size_kb = os.path.getsize(filepath) / 1024
                print(f"OK (via StealthySession, {size_kb:.1f} KB - {reason})")
                tracker.record_success(url)
                return filepath
            else:
                # P1-F: keep the validation reason for the final FAIL line.
                last_error = f"validation: {reason}"
        except Exception as e:
            last_error = f"browser: {e}"
            # P1-D: a tunnel failure counts toward the per-host breaker;
            # log the fast-fail line exactly when the threshold is reached.
            if tracker.record_failure(url, e):
                print(f"  [Tunnel] {TUNNEL_FAST_FAIL_MESSAGE}: {tunnel_failure_host(url)} "
                      f"(连续 {tracker.consecutive_failures(url)} 次 {TUNNEL_ERROR_MARKER})，跳过该站点后续浏览器尝试。")
            if owns_session and session_stealth is not None:
                try:
                    close_managed_stealthy_session(
                        session_stealth,
                        profile_dir=acquired_profile,
                        use_context_manager=False,
                    )
                except Exception:
                    pass
                session_stealth = None
                acquired_profile = None
            elif not owns_session and stealth_session_holder is not None and session_stealth is not None:
                # Reset broken shared session so next candidate can reopen cleanly if needed
                try:
                    close_managed_stealthy_session(
                        session_stealth,
                        profile_dir=stealth_session_holder.get("profile_dir"),
                        use_context_manager=False,
                    )
                except Exception:
                    pass
                stealth_session_holder["session"] = None
                stealth_session_holder["profile_dir"] = None
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass
            discard_temp_file(tmp_path)

    # Method 4: curl (cross-platform fallback)
    if deadline is not None and time.monotonic() >= deadline:
        reason_msg = last_error or "phase deadline reached"
        if error_out is not None:
            error_out["reason"] = reason_msg
        print(f"FAIL ({reason_msg})")
        return None
    # H9: curl writes to a temp file, which is validated and then committed
    # with os.replace; a failure only discards the temp file.
    tmp_path = None
    try:
        curl_cmd = "curl.exe" if sys.platform.startswith("win") else "curl"
        tmp_path = temp_path_for(filepath)
        curl_timeout = 120 if deadline is None else max(5, min(120, int(deadline - time.monotonic())))
        cmd = [curl_cmd, "--fail", "--max-time", str(curl_timeout), "-s", "-L"]
        if proxy:
            cmd.extend(["--proxy", proxy])
        else:
            cmd.extend(["--noproxy", "*"])
        cmd.extend(["-o", tmp_path, url])
        res = subprocess.run(cmd, timeout=curl_timeout + 5)
        if res.returncode == 0 and os.path.exists(tmp_path):
            # Re-home under the inferred extension (if any) so validation
            # sees the real extension, as in Method 1.
            if "." not in fname or fname.endswith(".bin"):
                with open(tmp_path, "rb") as _head_f:
                    _head = _head_f.read(8192)
                _inferred = infer_file_extension(_head, "")
                if _inferred:
                    _base = fname[:-4] if fname.endswith(".bin") else fname
                    fname = disambiguate_target_filename(output_dir, f"{_base}{_inferred}", url, manifest)
                    filepath = os.path.join(output_dir, fname)
                    _new_tmp = temp_path_for(filepath)
                    os.replace(tmp_path, _new_tmp)
                    tmp_path = _new_tmp
            is_val, reason = validate_downloaded_file(tmp_path)
            if is_val:
                commit_temp_file(tmp_path, filepath)
                tmp_path = None
                filepath = ensure_inferred_extension_on_disk(
                    filepath, output_dir, url, manifest=manifest
                )
                fname = os.path.basename(filepath)
                if "HTML table attachment" in reason and (filepath.endswith(".bin") or not os.path.splitext(filepath)[1]):
                    base_html = filepath[:-4] if filepath.endswith(".bin") else filepath
                    html_name = disambiguate_target_filename(output_dir, os.path.basename(base_html) + ".html", url, manifest)
                    new_path = os.path.join(output_dir, html_name)
                    if filepath != new_path:
                        os.replace(filepath, new_path)
                        filepath = new_path
                        fname = html_name
                size_kb = os.path.getsize(filepath) / 1024
                record_manifest_entry(manifest, fname, url, source_url=referer or "", table_ids=cand_table_ids)
                save_download_manifest(output_dir, manifest)
                print(f"OK (via {curl_cmd}, {size_kb:.1f} KB - {reason})")
                return filepath
            else:
                # P1-F: keep the validation reason for the final FAIL line.
                last_error = f"validation: {reason}"
    except Exception as e:
        last_error = f"curl: {e}"
    finally:
        discard_temp_file(tmp_path)

    if error_out is not None and last_error:
        error_out["reason"] = single_line(last_error)
    print(f"FAIL ({single_line(last_error)})" if last_error else "FAIL")
    return None


def fetch_page_html(
    url,
    session=None,
    play_cookies=None,
    headful=False,
    force_browser=False,
    cdp_url=None,
    use_bsk=False,
    bsk_browser=None,
    bsk_session=None,
    bsk_tab=None,
    bsk_runtime=None,
    proxy=None,
    tunnel_tracker=None,
    browser_budget=None,
    browser_goto_timeout=None,
    deadline=None,
    real_chrome: bool = False,
):
    """
    Fetch article page HTML, trying requests then Scrapling StealthyFetcher.
    Returns (html_content, status, final_url) for accurate base URL resolution.

    P1-D: ``proxy`` (``http://[user:pass@]host:port``, same syntax as
    journal_downloader.py --proxy) is passed to StealthyFetcher.fetch;
    ``tunnel_tracker`` (default: the run-shared tracker) fast-fails the
    browser attempt for a host whose tunnel failures reached the threshold.
    CDP / BrowserSkill paths attach to a live browser and cannot take a
    per-request proxy, so they are unchanged.
    P1 H-1: ``browser_budget`` (a run-shared BrowserFallbackBudget, or a
    fresh 30s-goto / 60s-total one when omitted) caps every browser
    attempt here: one goto runs at most the goto timeout (capped at the
    remaining total), and no browser attempt starts once the total is
    spent -- the caller then degrades to the OA mirror round instead of
    being killed inside a page load.
    P1 C: ``deadline`` (a ``time.monotonic()`` value, normally the run's
    phase deadline) is checked before *every* load this function would
    start -- once it has passed, no requests / BSK / CDP / browser load
    starts at all and ("", 0, url) is returned at once, so a load that
    returns late stops the phase instead of starting the next stage.
    The deadline also caps the requests timeout (30s hardcoded before)
    and, via the budget's phase awareness, every browser timeout, so
    one load can never run past the remaining phase budget. A deadline
    passed here always wins over a phase deadline the budget may
    already carry. When the underlying call is already in flight, its
    own timeout is the only interrupt available -- hence the clamp
    before launch, not a mid-flight cancel (no API here offers one).
    """
    html_content = ""
    final_url = url
    # P1-D: resolve the tunnel breaker (explicit tracker wins, else the
    # run-shared one).
    tracker = tunnel_tracker if tunnel_tracker is not None else _TUNNEL_TRACKER
    # P1 H-1: resolve the browser budget (explicit budget wins; a lone
    # goto timeout gets a fresh default-total budget; otherwise a fresh
    # default budget so a standalone call is still capped).
    if browser_budget is not None:
        budget = browser_budget
    elif browser_goto_timeout is not None:
        budget = BrowserFallbackBudget(goto_timeout=browser_goto_timeout)
    else:
        budget = BrowserFallbackBudget()
    # P1 C: the phase deadline caps every attempt below (and makes the
    # budget exhausted once it passes). An explicit deadline always
    # wins over one the budget already carries.
    if deadline is not None:
        budget.set_phase_deadline(deadline)
        if time.monotonic() >= deadline:
            # No load of any kind starts once the deadline has passed.
            return "", 0, url

    # Primary BrowserSkill Method: Fetch via Tencent BrowserSkill session
    if use_bsk and budget.exhausted:
        # P1 H-1: no browser attempt once the fallback budget is gone.
        budget.announce_exhausted()
    elif use_bsk:
        try:
            print(f"    (Fetching via Tencent BrowserSkill bsk ...)")
            bsk_html, bsk_status, bsk_final = fetch_page_via_browserskill(
                url,
                wait_selector=None,
                timeout=budget.attempt_timeout(),
                browser=bsk_browser,
                tab_id=bsk_tab,
                session=bsk_session,
                runtime=bsk_runtime,
            )
            if bsk_html and not page_fetch_is_failure(bsk_html, bsk_status):
                return bsk_html, bsk_status, bsk_final or url
            if bsk_html:
                print("    BrowserSkill page is blocked or an error page; falling through to default pipeline...")
        except Exception as e_bsk:
            if bsk_runtime and (bsk_runtime.browser or bsk_runtime.tab_id):
                raise
            print(f"    BrowserSkill fetch notice: {e_bsk}. Falling back to default pipeline...")

    # Primary CDP Method: Attach directly to running browser via CDP
    # P1 H-1: skipped outright once the fallback budget is gone; the
    # timeout is the capped goto timeout, not the old hardcoded 60s.
    # (CDP attaches to a live browser, so no per-request proxy or goto
    # timeout can be injected beyond this value -- see supp_finder.)
    if cdp_url and budget.exhausted:
        budget.announce_exhausted()
    elif cdp_url:
        try:
            wait_sel = None
            if force_browser:
                wait_sel = SUPP_WAIT_SELECTOR
            print(f"    (Attaching to live browser tab via CDP: {cdp_url} ...)")
            cdp_html, cdp_status, cdp_final, cdp_cookies = fetch_page_via_cdp(
                cdp_url, url, wait_selector=wait_sel, timeout=budget.attempt_timeout()
            )
            if cdp_html and not page_fetch_is_failure(cdp_html, cdp_status):
                if cdp_cookies:
                    if session:
                        for c in cdp_cookies:
                            session.cookies.set(c.get("name"), c.get("value"), domain=c.get("domain") or None, path=c.get("path", "/"))
                    if play_cookies is not None:
                        play_cookies.extend([c for c in cdp_cookies if c not in play_cookies])
                return cdp_html, cdp_status, cdp_final or url
            if cdp_html:
                print("    CDP page is blocked or an error page; falling through to StealthyFetcher...")
        except Exception as e_cdp:
            print(f"    CDP direct tab attachment failed: {e_cdp}. Falling through to StealthyFetcher...")

    # Method 1: requests session (fast, but often blocked by Cloudflare)
    if session and not force_browser and not cdp_url:
        try:
            # P1 C: the requests timeout is a real interrupt, but the
            # old hardcoded 30s could overshoot the phase on its own --
            # clamp it to the remaining phase budget when one is set.
            req_timeout = 15.0
            if deadline is not None:
                req_timeout = min(15.0, max(1.0, deadline - time.monotonic()))
            _sess_verify = getattr(session, "verify", True)
            if not isinstance(_sess_verify, bool):
                _sess_verify = True
            resp = session.get(url, timeout=req_timeout, verify=_sess_verify)
            if resp.status_code < 400 and resp.status_code != 202:
                enc = getattr(resp, "encoding", None)
                if isinstance(enc, str) and enc.lower() in ("iso-8859-1", "latin-1", "latin1"):
                    app_enc = getattr(resp, "apparent_encoding", None)
                    if isinstance(app_enc, str) and app_enc:
                        resp.encoding = app_enc
                final_url = resp.url or url
                text = resp.text or ""
                if not text.strip():
                    print("    (Empty response body, falling through to browser...)")
                else:
                    # H1: shared blocked-page check (challenge / login wall),
                    # not just the old Cloudflare substring list.
                    is_challenge = is_blocked_page(text) or (
                        "/verify/" in final_url.lower() and "cnki.net" in final_url.lower()
                    )
                    if HAS_SCANSCI and (_scansci_is_challenge_page or _scansci_is_elsevier_crasolve):
                        try:
                            visible_for_scan = strip_nonvisible_html(text)
                            if (
                                (_scansci_is_challenge_page and _scansci_is_challenge_page(visible_for_scan))
                                or (_scansci_is_elsevier_crasolve and _scansci_is_elsevier_crasolve(final_url, visible_for_scan))
                            ):
                                is_challenge = True
                        except Exception:
                            pass
                    if not is_challenge:
                        return text, resp.status_code, final_url
                    else:
                        print("    (Cloudflare / anti-bot challenge detected, falling through to browser...)")
            elif resp.status_code == 202:
                print("    (HTTP 202 WAF challenge shell, falling through to browser...)")
        except Exception:
            pass

    # Method 2: Scrapling StealthyFetcher (bypasses Cloudflare)
    # P1-D: skip the browser entirely once this host's tunnel failures
    # tripped the breaker -- the requests path above already had its
    # chance, and another browser launch would only burn the budget.
    # P1 H-1: skip it entirely once the fallback budget is gone, too --
    # the caller degrades to the OA mirror round instead.
    if budget.exhausted:
        budget.announce_exhausted()
        return "", 0, url
    if HAS_SCRAPLING and tracker.is_tripped(url):
        if tracker.take_skip_notice(url):
            print(f"    [Tunnel] {TUNNEL_FAST_FAIL_MESSAGE}: {tunnel_failure_host(url)} "
                  f"(连续 {tracker.consecutive_failures(url)} 次 {TUNNEL_ERROR_MARKER})，跳过浏览器抓取。")
        return "", 0, url
    if HAS_SCRAPLING:
        _attempt_ms = budget.attempt_timeout_ms()
        if _attempt_ms <= 0:
            budget.announce_exhausted()
            return "", 0, url
        sc_args = {
            "headless": not headful,
            "solve_cloudflare": True,
            "network_idle": False,
            # Scrapling 0.5.4 defaults load_dom=False
            # (domcontentloaded only); pin True so late-injected
            # supplementary links are not silently missed.
            "load_dom": True,
            "timeout": _attempt_ms,
            "retries": 1,
            "page_action": expand_page_accordions_action,
        }
        if real_chrome and not cdp_url:
            sc_args["real_chrome"] = True
        # P1-D: same --proxy syntax as journal_downloader.py; omitted
        # entirely when no proxy so unset behaviour is unchanged.
        if proxy:
            sc_args["proxy"] = proxy
        # P1 round-3 minor (a): the MITM proxy's CA trust config, same
        # on the first attempt and on the no-CDP retry below (it copies
        # sc_args) -- proxy mode only; no proxy means no trust keys.
        sc_args.update(proxy_browser_trust_kwargs(proxy))
        if cdp_url:
            sc_args["cdp_url"] = cdp_url
            print(f"    (Connecting over CDP to live browser: {cdp_url})")
        if force_browser:
            print("    (Forcing browser rendering to execute client-side JS...)")
            sc_args["wait_selector"] = SUPP_WAIT_SELECTOR
        if play_cookies:
            sc_args["cookies"] = normalize_playwright_cookies(play_cookies, default_url=url)

        try:
            page = stealthy_fetch_bounded(StealthyFetcher, url, **sc_args)
            html_content = str(page.html_content)
            final_url = getattr(page, "url", None) or url
            if page_fetch_is_failure(html_content, page.status):
                print("    StealthyFetcher page is blocked or an error page; falling through...")
                if not cdp_url:
                    return "", 0, final_url
                # Retry without CDP via the handler below.
                raise RuntimeError("StealthyFetcher returned a blocked page")
            _pc = getattr(page, "cookies", None)
            if isinstance(play_cookies, list) and isinstance(_pc, (list, tuple, dict)) and _pc:
                play_cookies[:] = merge_cookies(play_cookies, _pc)
            tracker.record_success(url)
            return html_content, page.status, final_url
        except Exception as e:
            print(f"    StealthyFetcher error: {e}")
            # P1-D: a tunnel failure counts toward the per-host breaker;
            # log the fast-fail line exactly when the threshold is reached.
            if tracker.record_failure(url, e):
                print(f"    [Tunnel] {TUNNEL_FAST_FAIL_MESSAGE}: {tunnel_failure_host(url)} "
                      f"(连续 {tracker.consecutive_failures(url)} 次 {TUNNEL_ERROR_MARKER})，跳过该站点后续浏览器尝试。")
            # P1 H-1: a failed browser attempt that spent the budget is
            # the downgrade point -- say so once, here, so the log shows
            # why the mirror round runs next instead of another browser.
            if budget.exhausted:
                budget.announce_exhausted()
            if cdp_url and not tracker.is_tripped(url) and not budget.exhausted:
                _nocdp_ms = budget.attempt_timeout_ms()
                if _nocdp_ms > 0:
                    print("    (Retrying without CDP using standalone stealth browser...)")
                    try:
                        sc_nocdp = dict(sc_args)
                        sc_nocdp.pop("cdp_url", None)
                        # P1 H-1: re-cap the retry at the remaining budget --
                        # the first attempt already spent goto time.
                        sc_nocdp["timeout"] = _nocdp_ms
                        page = stealthy_fetch_bounded(StealthyFetcher, url, **sc_nocdp)
                        html_content = str(page.html_content)
                        final_url = getattr(page, "url", None) or url
                        if page_fetch_is_failure(html_content, page.status):
                            print("    StealthyFetcher standalone page is blocked or an error page.")
                            return "", 0, final_url
                        tracker.record_success(url)
                        return html_content, page.status, final_url
                    except Exception as e2:
                        print(f"    StealthyFetcher standalone error: {e2}")
                        if tracker.record_failure(url, e2):
                            print(f"    [Tunnel] {TUNNEL_FAST_FAIL_MESSAGE}: {tunnel_failure_host(url)} "
                                  f"(连续 {tracker.consecutive_failures(url)} 次 {TUNNEL_ERROR_MARKER})，跳过该站点后续浏览器尝试。")
                        # P1 H-1: same downgrade point as the first attempt.
                        if budget.exhausted:
                            budget.announce_exhausted()

    return html_content, 0, final_url


def _quick_title_lookup(doi, url, allow_oa=True):
    """Try to get article title from Unpaywall / OpenAlex / CrossRef APIs (fast, no auth)."""
    try:
        doi_clean = extract_doi(doi) or extract_doi(url)
        if doi_clean:
            # First check Unpaywall & OpenAlex
            oa_res = resolve_oa_info(doi_clean, timeout=6) if allow_oa else None
            if oa_res and oa_res.title:
                clean_title = html.unescape(oa_res.title)
                clean_title = re.sub(r'[\\/*?:"<>|]', "_", clean_title)
                clean_title = re.sub(r'\s+', ' ', clean_title).strip()
                if len(clean_title) > 120:
                    clean_title = clean_title[:120]
                return clean_title

            # Fallback to CrossRef API
            crossref_email = os.environ.get("CROSSREF_EMAIL") or DEFAULT_UNPAYWALL_EMAIL
            resp = requests.get(
                f"https://api.crossref.org/works/{doi_clean}",
                timeout=10,
                headers={"User-Agent": f"ScanSci-Supp-Downloader/2.0 (mailto:{crossref_email})"},
            )
            if resp.status_code == 200:
                data = resp.json()
                titles = data.get("message", {}).get("title", [])
                if titles:
                    title = html.unescape(titles[0])
                    title = re.sub(r'[\\/*?:"<>|]', "_", title)
                    title = re.sub(r'\s+', ' ', title).strip()
                    if len(title) > 120:
                        title = title[:120]
                    return title
    except Exception:
        pass
    return None


def _try_page_scrape_supplements(url, article_dir, config, args, existing_files, bsk_runtime=None, deadline=None):
    """
    After CDN success, scrape the page for non-CDN supplement links.
    Falls back to browser rendering if raw HTML is blocked or incomplete (Fixing Issue #4).
    """
    try:
        cdp_target = getattr(args, "cdp_url", None)
        # P1-D: proxy / tunnel breaker for this run's browser attempts.
        _scrape_proxy = getattr(args, "proxy", None)
        # P1 H-1: bind post-success scrape budget to the shared phase deadline when provided.
        _scrape_budget = browser_budget_from_args(args, phase_deadline=deadline)
        session, play_cookies = _setup_authenticated_session_and_cookies(config, args, cdp_target=cdp_target)

        html_content, status, final_url = fetch_page_html(
            url,
            session,
            play_cookies,
            args.headful,
            use_bsk=bool(bsk_runtime and getattr(args, "browserskill", False)),
            bsk_runtime=bsk_runtime,
            proxy=_scrape_proxy,
            tunnel_tracker=_TUNNEL_TRACKER,
            browser_budget=_scrape_budget,
            deadline=deadline,
        )

        url_to_use = final_url or url
        effective_base = extract_effective_base_url(html_content, url_to_use)
        diag = find_all_candidates(html_content, effective_base, original_url=url)

        # Fallback to browser rendering if raw HTML yields no candidates or is incomplete
        # H3: also force the render when the static page shows dynamic
        # signals (diag.needs_browser) but the candidate set is empty or
        # the evidence check still reports missing files. The evidence
        # verdict is used here, not diag.is_incomplete alone: the two can
        # disagree (e.g. a singular "Additional file (7)" declaration is
        # seen by the legacy evidence file count but not by the H5 count).
        # When the supplements are already complete, do not force.
        _scrape_evidence = DiscoveryEvidence()
        _scrape_evidence.observe("publisher", html_content, effective_base)
        _scrape_inc, _ = _scrape_evidence.check(diag.candidates)
        _needs_browser_retry = bool(diag.needs_browser) and (not diag.candidates or _scrape_inc)
        if (not diag.candidates or diag.is_incomplete or _needs_browser_retry) and (HAS_SCRAPLING or (bsk_runtime and bsk_runtime.enabled)):
            print("    Raw HTML incomplete or blocked. Retrying with browser rendering for page scrape...")
            html_content_b, status_b, final_url_b = fetch_page_html(
                url,
                session,
                play_cookies,
                args.headful,
                force_browser=True,
                use_bsk=bool(bsk_runtime and bsk_runtime.enabled),
                bsk_runtime=bsk_runtime,
                proxy=_scrape_proxy,
                tunnel_tracker=_TUNNEL_TRACKER,
                browser_budget=_scrape_budget,
                deadline=deadline,
            )
            if html_content_b:
                html_content = html_content_b
                url_to_use = final_url_b or url_to_use
                effective_base = extract_effective_base_url(html_content, url_to_use)
                diag = find_all_candidates(html_content, effective_base, original_url=url)

        if not html_content:
            print("    Could not fetch page for additional links.")
            return article_dir

        # If folder is still a placeholder (e.g. "supplements" when input was a PII URL without DOI),
        # upgrade to the article title discovered from the scraped HTML.
        cur_basename = os.path.basename(os.path.normpath(article_dir))
        if cur_basename.lower() == "supplements" or is_placeholder_or_blocked_title(cur_basename):
            scraped_title = extract_article_title(html_content, default="")
            if scraped_title and not is_placeholder_or_blocked_title(scraped_title):
                new_dir = os.path.join(args.output_dir, scraped_title)
                if os.path.abspath(new_dir) != os.path.abspath(article_dir):
                    article_dir = migrate_or_merge_article_dir(article_dir, new_dir)
                    print(f"    Renamed folder from HTML title to: {os.path.abspath(article_dir)}")

        manifest = load_download_manifest(article_dir)
        downloaded_urls = {manifest_entry_url(v) for v in manifest.values()}
        existing_basenames = {os.path.basename(f) for f in existing_files}
        # P1-B: resume set by normalized filename, not just URL: a file
        # already downloaded via another mirror URL -- or left behind as a
        # _2 copy by an earlier run -- counts as already downloaded.
        downloaded_fnames = {
            k for k in (
                filename_dedup_key(name)
                for name in list(manifest)
                + [os.path.basename(f) for f in existing_files]
            ) if k is not None
        }
        if os.path.exists(article_dir):
            for f in os.listdir(article_dir):
                if f.startswith("."):
                    continue
                key = filename_dedup_key(f)
                if key is not None:
                    downloaded_fnames.add(key)
        downloaded_mmcs = set()
        for k, v in manifest.items():
            for s in (k, manifest_entry_url(v)):
                m = MMC_NUM_REGEX.search(s)
                if m:
                    downloaded_mmcs.add(int(m.group(1)))
        for f in existing_files:
            m = MMC_NUM_REGEX.search(os.path.basename(f))
            if m:
                downloaded_mmcs.add(int(m.group(1)))
        if os.path.exists(article_dir):
            for f in os.listdir(article_dir):
                # Skip dotfiles: H9 temp files (and the manifest) are
                # never downloaded files, even if a hard kill left one.
                if f.startswith("."):
                    continue
                m_f = MMC_NUM_REGEX.search(f)
                if m_f:
                    downloaded_mmcs.add(int(m_f.group(1)))

        seen_cand_urls = set()
        seen_cand_fnames = set()
        new_candidates = []
        for cand in diag.candidates:
            if cand.url in downloaded_urls or cand.url in seen_cand_urls:
                continue
            cand_fname = cand.filename or extract_filename_from_url(cand.url)
            if cand_fname in existing_basenames:
                continue
            # P1-B: same filename (normalized, _2 suffix ignored) already
            # downloaded in this run / a previous run, or seen twice in
            # this batch under different URLs -- download it once.
            cand_fkey = filename_dedup_key(cand_fname)
            if cand_fkey is not None and (cand_fkey in downloaded_fnames or cand_fkey in seen_cand_fnames):
                continue
            # Skip if candidate refers to an MMC file that was already downloaded
            m_cand = MMC_NUM_REGEX.search(cand.url + " " + cand_fname)
            if m_cand and int(m_cand.group(1)) in downloaded_mmcs:
                continue
            seen_cand_urls.add(cand.url)
            if cand_fkey is not None:
                seen_cand_fnames.add(cand_fkey)
            new_candidates.append(cand)

        if new_candidates:
            print(f"    Found {len(new_candidates)} additional supplement link(s):")
            for cand in new_candidates:
                print(f"      • {cand.filename}: {cand.url} ({cand.match_rule})")
            for cand in new_candidates:
                download_file(
                    cand,
                    article_dir,
                    session,
                    play_cookies,
                    bsk_runtime=bsk_runtime,
                    referer=url_to_use,
                    proxy=_scrape_proxy,
                    tunnel_tracker=_TUNNEL_TRACKER,
                )
        else:
            print("    No additional supplements found beyond CDN files.")

        # Check if page mentions MMC files that were not caught by HTML links or CDN
        pii = extract_pii_from_url(url_to_use) or extract_pii_from_url(url)
        if pii and not getattr(args, "skip_cdn", False):
            page_mmcs = {int(m.group(1)) for m in MMC_NUM_REGEX.finditer(html_content)}
            downloaded_mmcs = set()
            manifest = load_download_manifest(article_dir)
            for k, v in manifest.items():
                for s in (k, manifest_entry_url(v)):
                    m = MMC_NUM_REGEX.search(s)
                    if m:
                        downloaded_mmcs.add(int(m.group(1)))
            for f in existing_files:
                m = MMC_NUM_REGEX.search(os.path.basename(f))
                if m:
                    downloaded_mmcs.add(int(m.group(1)))
            if os.path.exists(article_dir):
                for f in os.listdir(article_dir):
                    # Skip dotfiles: H9 temp files (and the manifest) are
                    # never downloaded files, even if a hard kill left one.
                    if f.startswith("."):
                        continue
                    m_f = MMC_NUM_REGEX.search(f)
                    if m_f:
                        downloaded_mmcs.add(int(m_f.group(1)))
            missing_mmcs = page_mmcs - downloaded_mmcs
            if missing_mmcs:
                print(f"    Page mentions additional MMC file(s) {sorted(missing_mmcs)}; probing CDN...")
                extra_cdn_files = try_elsevier_cdn_brute_force(
                    pii, article_dir,
                    max_mmc=getattr(args, "max_mmc", 25),
                    max_consecutive_misses=getattr(args, "max_misses", 4),
                    known_mmcs=missing_mmcs,
                )
                if extra_cdn_files:
                    existing_files.extend(extra_cdn_files)
    except BrowserSkillError:
        raise
    except Exception as e:
        print(f"    Page scrape error: {e}")
    return article_dir


# ── Main Logic ───────────────────────────────────────────────────────────────

def print_tier_preserved_files(api_files, cdn_files, article_dir):
    """Confirm Tier A / Tier 0 files by name (P1-F).

    Used when no candidate list was found: the old line (``Preserved N
    API/CDN file(s); page completeness remains unverified``) hid which
    files those were -- #47's 3 mmc files were only visible by counting
    files on disk. Each file is listed with its size; a path that no
    longer resolves on disk (e.g. the folder was renamed after the
    download) is reported as such instead of being silently counted.

    Returns the number of listed files verified on disk (P1-G2).
    """
    seen = set()
    on_disk = 0
    for tier, files in (("Tier A", api_files or []), ("Tier 0", cdn_files or [])):
        for path in files:
            name = os.path.basename(path)
            if name in seen:
                continue
            seen.add(name)
            resolved = path if os.path.exists(path) else os.path.join(article_dir, name)
            if os.path.exists(resolved):
                on_disk += 1
                size_kb = os.path.getsize(resolved) / 1024
                print(f"  [{tier}] \u2713 {name} ({size_kb:.1f} KB, downloaded via {tier}, validated on download)")
            else:
                print(f"  [{tier}] ? {name} (listed as downloaded but not found on disk)")
    total = len(seen)
    print(f"  [Info] {total} API/CDN file(s) preserved; no candidate list was found, "
          f"so page completeness cannot be verified from the page.")
    return on_disk


def preserved_done_line(count, article_dir):
    """Countable Done line for the preserved-files path (P1-G2).

    Round-3 #13 (11/11) and #47 (3/3) downloaded via Tier 0 yet were
    scored failed-timeout downstream because this path printed no
    "✓ Done:" line at all. The count is real (files verified on disk)
    but there is no honest denominator -- page completeness is
    unverified -- so the line deliberately carries no N/M fraction.
    """
    return (f"\u2713 Done: {count} file(s) downloaded via Tier A/CDN "
            f"(page completeness unverified) to {os.path.abspath(article_dir)}")


def count_tier_files_on_disk(api_files, cdn_files, article_dir, successful=()):
    """Count Tier A / Tier 0 files verified on disk (P1-G remainder).

    The candidates-exist path of run_download counts only the
    candidate loop (plus the extra CDN probe) in its final Done
    fraction, so Tier A/Tier 0 files downloaded before the loop never
    entered either side -- round-3 #13 (Tier 0 11/11, candidate loop
    0) printed "✓ Done: 0/N" and was scored failed despite 11 real
    files on disk.

    Files are verified on disk by basename under the final article
    dir, with the same resolution as print_tier_preserved_files (the
    dir may have migrated since Tier A/Tier 0 ran, so a recorded path
    can be stale). A file the candidate loop already counted is
    excluded: the same file reached via both paths (e.g. a same-URL
    resume, which download_file reports as a loop success) must not
    be counted twice. Identity follows the P1-B contract --
    filename_dedup_key, so a _2 collision suffix does not split one
    file into two; a successful candidate with no usable filename
    also contributes the filename derived from its URL, so an
    empty-filename candidate cannot double-count either. Files with
    no identifying name (key None) are never excluded.
    """
    counted_keys = set()
    counted_urls = set()
    for cand in successful or ():
        for name in (getattr(cand, "filename", "") or "",
                     extract_filename_from_url(cand.url or "")):
            key = filename_dedup_key(name)
            if key is not None:
                counted_keys.add(key)
        cand_url = (getattr(cand, "url", "") or "").split("#")[0].strip()
        if cand_url:
            counted_urls.add(_normalize_url_for_dedup(cand_url))
    manifest = load_download_manifest(article_dir) if article_dir and os.path.isdir(article_dir) else {}
    seen = set()
    on_disk = 0
    for files in (api_files or [], cdn_files or []):
        for path in files:
            name = os.path.basename(path)
            if name in seen:
                continue
            seen.add(name)
            key = filename_dedup_key(name)
            if key is not None and key in counted_keys:
                continue
            m_url = manifest_entry_url(manifest.get(name)).split("#")[0].strip()
            if m_url and _normalize_url_for_dedup(m_url) in counted_urls:
                continue
            resolved = path if os.path.exists(path) else os.path.join(article_dir, name)
            if os.path.exists(resolved):
                on_disk += 1
    return on_disk


# ── P1-E2: Phase B seeds from the Phase A candidate list ──────────────────

SEED_CANDIDATES_FILENAMES = (
    "supplementary_candidates.json",
    "supplementary_candidates.partial.json",
)


def _seed_search_dirs(article_dir):
    """Directories to search for a Phase A seed list, in order.

    article_dir itself first, then each immediate subdirectory of
    its parent (the -o output dir), sorted by name for determinism.
    Phase A writes the list into <output>/<Phase A title>/ while
    Phase B's article_dir can be a different sibling --
    <output>/supplements, or a title extracted from a different page
    source (publisher HTML vs OA mirror title, or a failed fetch
    leaving the placeholder) -- and run_download only ever
    migrates/merges <output>/supplements, never a sibling title dir,
    so the file is often one directory over.

    Only one level down: the seed payload carries no DOI/title to
    attribute a file with, so a recursive walk could pick up another
    article's list when -o is shared across papers. With the usual
    per-article -o (one output dir per paper, as the test runner
    uses), every sibling here is a title variant of the same article.
    """
    root = os.path.abspath(article_dir)
    dirs = [root]
    parent = os.path.dirname(root)
    if parent and parent != root:
        try:
            entries = sorted(os.scandir(parent), key=lambda e: e.name)
        except OSError:
            entries = []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
            except OSError:
                is_dir = False
            if is_dir and os.path.abspath(entry.path) != root:
                dirs.append(os.path.abspath(entry.path))
    return dirs


def load_seed_candidates(article_dir):
    """Load the Phase A candidate list for this article (P1-E2).

    Phase A (journal_downloader.py) streams every discovered candidate
    to supplementary_candidates(.partial).json in the article directory
    so a timeout leaves them readable on disk. Phase B used to
    re-discover from scratch and never read that file: round 3
    preserved 348 candidates across 15 papers that nobody downloaded
    from.

    The list is searched for in article_dir itself first, then in
    each immediate subdirectory of the output dir (see
    _seed_search_dirs): Phase A and Phase B can resolve different
    titles for the same article, so the file often sits in a sibling
    title directory. The final list wins over the partial one across
    locations; within one filename kind, article_dir wins, then
    siblings in name order. A corrupt file falls through to the next
    candidate location instead of aborting the run; a parseable file
    -- even one with zero candidates -- is authoritative and stops
    the search, as before. Entries without a URL are skipped.

    Returns (candidates, source) -- ([], None) when nothing usable
    is on disk. source is the bare filename for a file in article_dir
    itself, otherwise "<subdir>/<filename>" so the log line shows
    which title directory the seed came from.
    """
    search_dirs = _seed_search_dirs(article_dir)
    root_abs = os.path.abspath(article_dir)
    for name in SEED_CANDIDATES_FILENAMES:
        for directory in search_dirs:
            path = os.path.join(directory, name)
            if not os.path.exists(path):
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                continue
            entries = payload.get("candidates", []) if isinstance(payload, dict) else []
            cands = []
            for entry in entries:
                cand = Candidate.from_dict(entry)
                if cand is not None:
                    cands.append(cand)
            if os.path.abspath(directory) == root_abs:
                source = name
            else:
                source = os.path.join(os.path.basename(directory), name)
            return cands, source
    return [], None


def merge_seed_candidates(candidates, seeds):
    """Append seed candidates whose URL is new; return (merged, added).

    Lossless and input-preserving: existing candidates keep their
    order, seeds follow in file order, duplicates by URL are skipped
    (the later dedupe_candidates pass still handles filename-level
    duplicates across tiers).
    """
    known = {c.url for c in candidates}
    added = [c for c in seeds if c.url not in known]
    return list(candidates) + added, len(added)


def main():
    parser = argparse.ArgumentParser(description="ScanSci Integrated Supplementary Downloader v3")
    parser.add_argument("url_or_doi", help="DOI or landing page URL of the paper")
    parser.add_argument("-o", "--output-dir", default="./journal_downloads", help="Output directory")
    parser.add_argument("--no-vpn", action="store_true", help="Disable WebVPN proxying")
    parser.add_argument("--no-cookies", action="store_true", help="Disable scansci-pdf cookies injection")
    parser.add_argument("--no-api", action="store_true", help="Skip publisher Full Text API fast tiers (Elsevier API / Springer TDM API)")
    parser.add_argument("--headful", action="store_true", help="Show browser window during scraping")
    parser.add_argument("--skip-cdn", action="store_true", help="Skip CDN brute-force (Tier 0)")
    parser.add_argument("--max-mmc", type=int, default=25, help="Max mmc number to scan in CDN brute-force (default: 25)")
    parser.add_argument("--max-misses", type=int, default=4, help="Max consecutive misses before stopping CDN probe (default: 4)")
    # P1-D: same --proxy syntax as journal_downloader.py; plumbed to the
    # StealthyFetcher / StealthySession browser layer.
    parser.add_argument("--proxy", default=None, help="Proxy URL (e.g. http://user:pass@host:port)")
    parser.add_argument("--tunnel-fail-threshold", type=int, default=DEFAULT_TUNNEL_FAILURE_THRESHOLD,
                        help="Consecutive ERR_TUNNEL_CONNECTION_FAILED failures per host before fast-failing "
                             "that host's browser attempts (default: 3)")
    # P1-CE: same single-phase budget as journal_downloader.py (default
    # 150s); the download loop stops cleanly at the deadline instead of
    # being killed mid-list.
    parser.add_argument("--phase-timeout", type=float, default=DEFAULT_PHASE_TIMEOUT_SECONDS,
                        help="Overall budget in seconds for this phase (discovery + download). "
                             "On expiry, downloading stops and already-downloaded files are kept. "
                             "Every page load is additionally capped at the remaining phase budget, "
                             "so one load can never run past the deadline (default: 150)")
    # P1 H-1: the browser fallback gets its own quotas -- one page goto
    # at most 30s, 60s of browser time in total per phase. Either quota
    # running out degrades to the OA mirror round instead of killing
    # the phase inside one page load (round 3: #1 hung 120s+ on
    # nature.com, mirrors never ran, 0 files).
    # P1 C: both quotas are additionally capped at the remaining phase
    # budget -- a single goto runs at most min(goto, total remaining,
    # phase remaining), and the fallback budget counts as exhausted
    # once the phase deadline passes.
    parser.add_argument("--browser-goto-timeout", type=float, default=DEFAULT_BROWSER_GOTO_TIMEOUT_SECONDS,
                        help="Max seconds for one browser page load (goto) in the "
                             "fallback path, capped at the remaining phase budget "
                             "(default: 30)")
    parser.add_argument("--browser-fallback-budget", type=float, default=DEFAULT_BROWSER_FALLBACK_BUDGET_SECONDS,
                        help="Max total seconds of browser fallback time per phase, "
                             "capped at the remaining phase budget; "
                             "once spent, the run degrades to the OA mirror round "
                             "instead of launching another browser (default: 60)")
    parser.add_argument("--list-only", action="store_true", help="Only list found links with diagnostic evidence, don't download")
    parser.add_argument("--oa", action="store_true", help="Prioritize / prefer Open Access repository mirrors (PMC, Europe PMC, etc.) via Unpaywall & OpenAlex")
    parser.add_argument("--no-oa", action="store_true", help="Disable automatic Open Access repository mirror query and penetration")
    parser.add_argument("--cdp", action="store_true", help="Connect to running Chromium browser via CDP (inherits live session, cookies, Cloudflare bypass)")
    parser.add_argument("--cdp-url", default=None, help="Custom CDP endpoint URL or port (e.g. http://127.0.0.1:9222, ws://... or 9222)")
    add_browserskill_arguments(parser)
    add_auto_browser_arguments(parser)
    parser.add_argument("--convert-markdown", "--markitdown", dest="convert_markdown", action="store_true", help="Convert downloaded supplementary documents (.docx, .xlsx, .pdf) to Markdown via Microsoft MarkItDown")
    args = parser.parse_args()

    # P1-D: fail fast on a malformed --proxy instead of silently going
    # direct (run_download re-validates for direct callers).
    if args.proxy:
        try:
            playwright_proxy_config(args.proxy)
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc

    with runtime_from_args(args, parser) as bsk_runtime:
        try:
            return run_download(args, bsk_runtime)
        except BrowserSkillError as exc:
            print(f"BrowserSkill: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc


def run_download(args, bsk_runtime):
    _prev_profile_tls = set_thread_persistent_profile(
        profile_dir=getattr(args, "profile_dir", None),
        enabled=(False if getattr(args, "no_persistent_profile", False) else None),
    )
    try:
        return _run_download_impl(args, bsk_runtime)
    finally:
        set_thread_persistent_profile(profile_dir=_prev_profile_tls[0], enabled=_prev_profile_tls[1])


def _run_download_impl(args, bsk_runtime):

    # P1-CE: the phase budget (default 150s, --phase-timeout), shared by
    # discovery and the download loop below.
    phase_timeout = resolve_phase_timeout(getattr(args, "phase_timeout", None))
    phase_deadline = time.monotonic() + phase_timeout
    download_reserve = min(30.0, phase_timeout * 0.25)
    discovery_retry_deadline = phase_deadline - download_reserve
    print(f"  Phase timeout: {phase_timeout:g}s")

    def _discovery_retry_allowed(has_candidates: bool) -> bool:
        """Reserve a download window once candidates are already in hand so
        secondary discovery stages cannot starve actual file downloads."""
        now = time.monotonic()
        if now >= phase_deadline:
            return False
        if has_candidates and now >= discovery_retry_deadline:
            return False
        return True

    # P1 H-1: the browser fallback's own quota (default: one goto 30s,
    # 60s total per phase), shared by every browser attempt below.
    # P1 C: the run's phase deadline is passed in as well, so the
    # fallback quota can never outlive the phase: one attempt runs at
    # most min(goto, total remaining, phase remaining), and the budget
    # counts as exhausted once the phase deadline passes.
    browser_budget = browser_budget_from_args(args, phase_deadline=phase_deadline)
    print(f"  Browser fallback budget: {browser_budget.goto_timeout:g}s per page, "
          f"{browser_budget.total_budget:g}s total")

    def _browser_allowed():
        """True while the fallback budget lasts. Once it is gone, log
        the downgrade line (once) and return False -- callers then skip
        the browser attempt and the OA mirror round (already run, P1
        H-1 reorder) / download round still proceed. Only called when
        a browser attempt is actually pending, so a complete run never
        logs a spurious exhaustion."""
        if browser_budget.exhausted:
            browser_budget.announce_exhausted()
            return False
        return True

    # P1-D: validate the proxy up front (fail fast on a typo'd value
    # instead of silently going direct) and arm the per-host tunnel
    # breaker for this run with the CLI threshold.
    proxy = getattr(args, "proxy", None)
    if proxy:
        playwright_proxy_config(proxy)
        print(f"  Proxy: {redact_proxy_url(proxy)}")
    try:
        _TUNNEL_TRACKER.threshold = max(
            1, int(getattr(args, "tunnel_fail_threshold", DEFAULT_TUNNEL_FAILURE_THRESHOLD)
                   or DEFAULT_TUNNEL_FAILURE_THRESHOLD))
    except (TypeError, ValueError):
        _TUNNEL_TRACKER.threshold = DEFAULT_TUNNEL_FAILURE_THRESHOLD
    _TUNNEL_TRACKER.reset()

    config = load_config() if callable(globals().get("load_config")) else {}
    if os.environ.get("ELSEVIER_API_KEY"):
        config["elsevier_api_key"] = os.environ["ELSEVIER_API_KEY"].strip()
    if os.environ.get("IS_CAMPUS_NETWORK"):
        val = os.environ["IS_CAMPUS_NETWORK"].strip().lower()
        config["is_campus_network"] = val in ("1", "true", "yes", "y")
    if os.environ.get("ELSEVIER_INSTTOKEN"):
        config["elsevier_insttoken"] = os.environ["ELSEVIER_INSTTOKEN"].strip()
    if os.environ.get("SPRINGER_API_KEY"):
        config["springer_api_key"] = os.environ["SPRINGER_API_KEY"].strip()
    if os.environ.get("CROSSREF_EMAIL"):
        config["crossref_email"] = os.environ["CROSSREF_EMAIL"].strip()
    if os.environ.get("UNPAYWALL_EMAIL"):
        config["unpaywall_email"] = os.environ["UNPAYWALL_EMAIL"].strip()
    if os.environ.get("SCANSCI_PDF_PROXY"):
        config["network_proxy"] = os.environ["SCANSCI_PDF_PROXY"].strip()
    if proxy:
        config["_cli_proxy"] = proxy
    else:
        cfg_proxy = resolve_scansci_proxy(config)
        if cfg_proxy:
            playwright_proxy_config(cfg_proxy)
            proxy = cfg_proxy
            print(f"  Proxy (config): {redact_proxy_url(proxy)}")
    set_thread_persistent_profile(
        profile_dir=getattr(args, "profile_dir", None) or config.get("browser_profile_dir"),
        enabled=is_persistent_profile_enabled(
            no_persistent_profile=bool(getattr(args, "no_persistent_profile", False)),
            config=config,
        ),
    )
    os.makedirs(args.output_dir, exist_ok=True)

    if getattr(args, "browserskill", False):
        print("  [BrowserSkill] Tencent BrowserSkill mode active")

    cdp_target = args.cdp_url
    if args.cdp and not cdp_target:
        detected = discover_active_cdp_port()
        if detected:
            print(f"  [CDP] Discovered running browser at {detected[0]} (ws: {detected[1]})")
            cdp_target = detected[0]
        else:
            print("  [CDP] No active browser CDP port detected.")

    ws_cdp_url = resolve_cdp_ws_url(cdp_target) if cdp_target else None
    if ws_cdp_url:
        print(f"  [CDP] Live browser session active: {ws_cdp_url}")

    # ── Step 1: Resolve DOI / URL (with Springer TDM 10.1007 fast lane) ───
    doi = args.url_or_doi
    if HAS_SCANSCI and isinstance(doi, str):
        try:
            from scansci_pdf.identifiers import normalize_doi_unicode
            _doi_stripped = doi.strip()
            _doi_url_m = re.match(r"^(https?://(?:dx\.)?doi\.org/)(.+)$", _doi_stripped, re.IGNORECASE)
            if _doi_url_m:
                _norm_part = normalize_doi_unicode(_doi_url_m.group(2))
                if _norm_part:
                    doi = f"{_doi_url_m.group(1)}{_norm_part}"
            elif _doi_stripped.lower().startswith("doi:"):
                _norm_part = normalize_doi_unicode(_doi_stripped[4:].strip())
                if _norm_part:
                    doi = _norm_part
            elif not _doi_stripped.lower().startswith(("http://", "https://")):
                _norm_part = normalize_doi_unicode(_doi_stripped)
                if _norm_part:
                    doi = _norm_part
        except Exception:
            pass

    article_dir = os.path.join(args.output_dir, "supplements")
    api_files = []
    tdm_res = None
    tdm_attempted = False
    tdm_seed_candidates = []

    _doi_lower = str(doi or "").strip().lower()
    _is_explicit_non_springer_url = (
        _doi_lower.startswith(("http://", "https://"))
        and "doi.org" not in _doi_lower
        and "springer.com" not in _doi_lower
    )
    _pre_springer_doi = extract_springer_1007_doi(doi)
    if (
        _pre_springer_doi
        and not args.no_api
        and config.get("springer_api_key")
        and not _is_explicit_non_springer_url
    ):
        tdm_attempted = True
        tdm_res = try_springer_tdm_api(doi, config, proxy=proxy, deadline=phase_deadline)

    if tdm_res is not None and tdm_res.ok:
        url = (
            normalize_url(doi)
            if (_doi_lower.startswith(("http://", "https://")) and "doi.org" not in _doi_lower)
            else tdm_res.canonical_url
        )
        print(f"  Canonical:   {url}")
    else:
        url = resolve_doi_url(doi)
        url = normalize_url(url)
        print(f"  Normalized:  {url}")
        if not tdm_attempted and not args.no_api and config.get("springer_api_key"):
            _post_springer_doi = extract_springer_1007_doi(url)
            if _post_springer_doi:
                tdm_attempted = True
                tdm_res = try_springer_tdm_api(_post_springer_doi, config, proxy=proxy, deadline=phase_deadline)

    # ── Step 1b: Tier A (Springer TDM) fast path — skip browser when complete
    if tdm_res is not None and tdm_res.ok:
        if tdm_res.title and not is_placeholder_or_blocked_title(tdm_res.title):
            article_dir = os.path.join(args.output_dir, tdm_res.title)
        tdm_evidence = DiscoveryEvidence()
        tdm_evidence.observe(
            "springer_tdm",
            tdm_res.synthetic_html,
            tdm_res.canonical_url,
            article_text=tdm_res.declaration_text,
        )
        tdm_inc, tdm_inc_reason = tdm_evidence.check(tdm_res.candidates)

        if tdm_res.candidates and not tdm_inc and tdm_res.unresolved_supp_elements == 0:
            print(f"  Title:       {tdm_res.title or 'supplements'}")
            print(f"  Folder:      {article_dir}")
            print(f"  Found {len(tdm_res.candidates)} supplementary file(s) via Springer TDM API:")
            for i, cand in enumerate(tdm_res.candidates, 1):
                print(f"    [{i}] {cand.filename}")
                print(f"        URL:     {cand.url}")
                if cand.link_text:
                    print(f"        Text:    {cand.link_text}")
                print(f"        Section: {cand.section} | Rule: {cand.match_rule}")
            if tdm_evidence.describe():
                print(f"  [Info] {tdm_evidence.describe()}")
            if args.list_only:
                print("  [Tier A: Springer TDM] Discovery complete without browser.")
                return

            tdm_paths, tdm_ok_cands, tdm_failed_cands = download_springer_tdm_candidates(
                tdm_res.candidates, article_dir, proxy=proxy, deadline=phase_deadline
            )
            if tdm_paths:
                api_files.extend(tdm_paths)
            if not tdm_failed_cands and len(tdm_ok_cands) == len(tdm_res.candidates):
                print(
                    f"\n✓ Done: {len(tdm_ok_cands)}/{len(tdm_res.candidates)} "
                    f"files downloaded to {os.path.abspath(article_dir)}"
                )
                if getattr(args, "convert_markdown", False):
                    print("\n  [Post-Processing] Converting downloaded supplements to Markdown via Microsoft MarkItDown...")
                    converted = convert_directory_supplements(article_dir)
                    print(f"  Converted {len(converted)} file(s) to Markdown sidecars.")
                return
            print(
                f"  [Tier A: Springer TDM] {len(tdm_failed_cands)} file(s) need fallback recovery; "
                f"preserving {len(tdm_paths)} file(s) and continuing to Tier 1/2 / OA..."
            )
            tdm_seed_candidates = list(tdm_res.candidates)
        elif (
            not tdm_res.candidates
            and not tdm_res.mentions_supplements
            and tdm_res.unresolved_supp_elements == 0
            and not args.headful
            and not args.oa
            and not getattr(args, "browserskill", False)
            and not args.cdp
            and not args.cdp_url
        ):
            print(f"  Title:       {tdm_res.title or 'supplements'}")
            print("  [Tier A: Springer TDM] Full-text JATS XML contains no linked or mentioned supplementary material; skipping browser.")
            print("  No supplementary links found in Springer TDM full-text XML.")
            return
        else:
            if tdm_res.candidates:
                print(
                    f"  [Tier A: Springer TDM] Partial discovery ({len(tdm_res.candidates)} candidate(s); "
                    f"{tdm_inc_reason or 'unresolved supplement elements'}); continuing to Tier 1/2 / OA..."
                )
            else:
                print(
                    "  [Tier A: Springer TDM] Full-text XML mentions supplementary material without direct links; "
                    "continuing to Tier 1/2 / OA..."
                )
            tdm_seed_candidates = list(tdm_res.candidates)

    # Extract PII for Elsevier CDN (before WebVPN / EZProxy transformation)
    pii = extract_pii_from_url(url) or extract_pii_from_url(doi)

    # Institutional URL conversion / campus connector routing
    if not args.no_vpn and HAS_SCANSCI:
        if _is_campus_connector_active(config):
            socks5 = _scansci_get_socks5_proxy(config) if _scansci_get_socks5_proxy else ""
            print(f"  [Campus Connector] EasyConnect/aTrust SOCKS5 direct mode active ({redact_proxy_url(socks5) if socks5 else 'proxy'})")
        elif vpnsci_is_configured(config):
            if _scansci_webvpn_session_status is not None and not getattr(args, "no_cookies", False):
                try:
                    wv_status = _scansci_webvpn_session_status(config)
                    if wv_status == "expired":
                        print("  [WebVPN] Saved WebVPN cookies appear expired; re-login via scansci-pdf or login_publishers.py if institutional access fails.")
                    elif wv_status == "valid":
                        print("  [WebVPN] Saved WebVPN session verified active.")
                except Exception:
                    pass
            webvpn_base = _get_webvpn_base(config)
            vpn_url = convert_url(url, webvpn_base, config)
            if vpn_url and vpn_url != url:
                print(f"  WebVPN URL:  {vpn_url}")
                url = vpn_url
        elif config.get("ezproxy_enabled") and _scansci_make_ezproxy_url is not None:
            ez_url = _scansci_make_ezproxy_url(url, config)
            if ez_url and ez_url != url:
                print(f"  EZProxy URL: {ez_url}")
                url = ez_url

    if pii:
        print(f"  Elsevier PII: {pii}")

    # ── Step 2: Tier A — Elsevier API Campus-IP (fastest if on campus) ────
    known_mmcs = set()
    is_elsevier_target = (
        "10.1016" in str(doi)
        or "10.1016" in str(url)
        or bool(pii)
        or any(d in str(url).lower() for d in ("sciencedirect.com", "elsevier.com", "cell.com", "thelancet.com"))
    )
    if not args.no_api and not args.list_only and is_elsevier_target:
        api_files, detected_mmcs = try_elsevier_api_campus(doi, pii, article_dir, config)
        known_mmcs.update(detected_mmcs)

    # Partial API success must still pass through CDN, page and OA discovery.

    # ── Step 3: Tier 0 — CDN Brute-Force (fast, no auth) ─────────────────
    cdn_files = []
    api_mmc_ids = {int(match.group(1)) for path in api_files
                   if (match := MMC_NUM_REGEX.search(os.path.basename(path)))}
    api_missing_mmcs = known_mmcs - api_mmc_ids
    if pii and not args.skip_cdn and not args.list_only and (not api_files or api_missing_mmcs):
        tier0_budget = min(phase_deadline, time.monotonic() + min(25.0, phase_timeout * 0.25))
        cdn_files = try_elsevier_cdn_brute_force(
            pii, article_dir,
            max_mmc=args.max_mmc,
            max_consecutive_misses=args.max_misses,
            known_mmcs=known_mmcs,
            deadline=tier0_budget,
        )

    # Keep successful artifacts while discovering remaining sources.

    # Start the browser fallback clock when Tier 1/2 actually begins so Tier A/Tier 0
    # HTTP probing does not pre-consume browser_fallback_budget (phase_deadline still caps it).
    if not getattr(browser_budget, "_announced", False):
        browser_budget._started_at = time.monotonic()

    # ── Step 4: Tier 1/2 — Page Scrape + Link Download ───────────────────
    print(f"\n[Tier 1/2] Fetching article page for supplement links...")

    session, play_cookies = _setup_authenticated_session_and_cookies(config, args, cdp_target=cdp_target)

    # Fetch page with redirect resolution (Fixing Issue #1)
    # P1 C: the phase deadline rides along, so a load that starts
    # after the deadline never starts, and a load that returns late
    # stops the phase instead of starting the next stage.
    html_content, status, final_url = fetch_page_html(
        url,
        session,
        play_cookies,
        args.headful,
        cdp_url=ws_cdp_url,
        use_bsk=getattr(args, "browserskill", False),
        bsk_browser=getattr(args, "bsk_browser", None),
        bsk_runtime=bsk_runtime,
        bsk_tab=getattr(args, "bsk_tab", None),
        proxy=proxy,
        tunnel_tracker=_TUNNEL_TRACKER,
        browser_budget=browser_budget,
        deadline=phase_deadline,
    )
    if (not html_content or (status is not None and status >= 400)) and bsk_runtime.enabled and not args.browserskill and _browser_allowed():
        try:
            html_content, status, final_url = fetch_page_via_browserskill(
                url, timeout=browser_budget.attempt_timeout(), runtime=bsk_runtime)
        except BrowserSkillError as exc:
            if bsk_runtime.browser or bsk_runtime.tab_id:
                raise
            print(f"  [BrowserSkill] Recovery failed: {exc}")
    _chooser_seed_urls = []
    _tried_chooser_urls = []
    if is_crossref_chooser_url(final_url or url) and time.monotonic() < phase_deadline:
        chooser_urls = extract_crossref_chooser_urls(
            html_str=html_content or "",
            doi=doi or (args.url_or_doi if is_doi(args.url_or_doi) else ""),
            proxy=proxy or "",
            crossref_email=str(config.get("crossref_email") or config.get("unpaywall_email") or ""),
        )
        _chooser_seed_urls = list(chooser_urls)
        for ch_url in chooser_urls[:2]:
            if time.monotonic() >= phase_deadline:
                break
            _tried_chooser_urls.append(ch_url)
            print(f"  [chooser] Retrying Crossref chooser target: {ch_url}")
            ch_html, ch_status, ch_final = fetch_page_html(
                ch_url,
                session,
                play_cookies,
                args.headful,
                cdp_url=ws_cdp_url,
                use_bsk=getattr(args, "browserskill", False),
                bsk_browser=getattr(args, "bsk_browser", None),
                bsk_runtime=bsk_runtime,
                bsk_tab=getattr(args, "bsk_tab", None),
                proxy=proxy,
                tunnel_tracker=_TUNNEL_TRACKER,
                browser_budget=browser_budget,
                deadline=phase_deadline,
            )
            if ch_html and (ch_status is None or ch_status < 400) and not is_blocked_page(ch_html):
                html_content, status, final_url = ch_html, ch_status, ch_final or ch_url
                break
            if ch_html and not html_content:
                html_content, status, final_url = ch_html, ch_status, ch_final or ch_url
    if not html_content:
        print("  ERROR: Failed to fetch article page.")
        print("  Continuing with OA discovery where a DOI is available.")
        html_content = ""
        final_url = final_url or url

    _initial_page_blocked = (not html_content) or page_fetch_is_failure(html_content, status)
    effective_headful = bool(getattr(args, "headful", False))
    effective_real_chrome = False

    url = final_url
    effective_base = extract_effective_base_url(html_content, url)
    print(f"  Status:    {status}")
    if url != args.url_or_doi:
        print(f"  Final URL: {url}")
    if effective_base != url:
        print(f"  Base URL:  {effective_base}")

    article_dirname = extract_article_title(html_content, default="supplements")
    if (
        is_placeholder_or_blocked_title(article_dirname)
        and tdm_res is not None
        and tdm_res.ok
        and tdm_res.title
        and not is_placeholder_or_blocked_title(tdm_res.title)
    ):
        article_dirname = tdm_res.title
    target_dir = os.path.join(args.output_dir, article_dirname)
    article_dir = migrate_or_merge_article_dir(article_dir, target_dir) if os.path.exists(article_dir) else target_dir
    print(f"  Title:     {article_dirname}")
    print(f"  Folder:    {article_dir}")

    def _refresh_dir_from_html_or_title(new_html=None, raw_title=None):
        nonlocal article_dirname, article_dir
        new_t = ""
        if raw_title and not is_placeholder_or_blocked_title(raw_title):
            new_t = extract_article_title(f"<title>{html.escape(raw_title)}</title>", default="") or sanitize_filename(raw_title)
        elif new_html:
            extracted = extract_article_title(new_html, default="")
            if extracted and not is_placeholder_or_blocked_title(extracted):
                new_t = extracted
        if not new_t or is_placeholder_or_blocked_title(new_t):
            return
        if is_placeholder_or_blocked_title(article_dirname) or new_t != article_dirname:
            target_dir = os.path.join(args.output_dir, new_t)
            if os.path.abspath(target_dir) != os.path.abspath(article_dir):
                if os.path.exists(article_dir):
                    article_dir = migrate_or_merge_article_dir(article_dir, target_dir)
                else:
                    article_dir = target_dir
                article_dirname = os.path.basename(article_dir)
                print(f"  Updated Title:  {article_dirname}")
                print(f"  Updated Folder: {article_dir}")

    # Scan for candidates with unified rules and diagnostics
    print("\n  Scanning for supplementary data links...")
    diag = find_all_candidates(html_content, effective_base, original_url=args.url_or_doi)
    candidates = diag.candidates
    if not candidates or any(c.extra_info.get("sciengine_attachment") for c in candidates):
        _se_proxies = {"http": proxy, "https": proxy} if proxy else None
        se_cands, se_title = (
            fetch_sciengine_api_candidates(args.url_or_doi, source_url=url or effective_base, proxies=_se_proxies)
            if _se_proxies
            else fetch_sciengine_api_candidates(args.url_or_doi, source_url=url or effective_base)
        )
        if se_title and is_placeholder_or_blocked_title(article_dirname):
            _refresh_dir_from_html_or_title(raw_title=se_title)
        if se_cands:
            non_synth = [c for c in candidates if not c.extra_info.get("sciengine_attachment")]
            seen_se = {c.url for c in non_synth}
            candidates = non_synth + [c for c in se_cands if c.url not in seen_se]
            diag.candidates = candidates
            diag.needs_browser = False
            diag.is_incomplete, diag.incomplete_reason = is_result_obviously_incomplete(
                candidates, html_content, article_text=getattr(diag, "_article_text", None)
            )
    if not candidates and (is_diva_target(args.url_or_doi) or is_diva_target(url)):
        diva_cands, diva_title = discover_diva_candidates(
            args.url_or_doi if is_diva_target(args.url_or_doi) else url,
            proxy=proxy or "",
        )
        if diva_title and is_placeholder_or_blocked_title(article_dirname):
            _refresh_dir_from_html_or_title(raw_title=diva_title)
        if diva_cands:
            candidates = diva_cands
            diag.candidates = candidates
            diag.needs_browser = False
    if not candidates and (is_gsa_or_gsw_target(args.url_or_doi) or is_gsa_or_gsw_target(url)):
        gsa_cands, gsa_title = discover_gsa_figshare_candidates(
            args.url_or_doi if is_gsa_or_gsw_target(args.url_or_doi) else url,
            proxy=proxy or "",
            crossref_email=str(config.get("crossref_email") or config.get("unpaywall_email") or ""),
        )
        if gsa_title and is_placeholder_or_blocked_title(article_dirname):
            _refresh_dir_from_html_or_title(raw_title=gsa_title)
        if gsa_cands:
            candidates = gsa_cands
            diag.candidates = candidates
            diag.needs_browser = False
    figshare_doi = (
        extract_doi(doi)
        or extract_doi(args.url_or_doi)
        or extract_doi(url)
        or extract_doi_from_html(html_content or "")
    )
    if not candidates and figshare_doi:
        fig_cands, fig_title = discover_figshare_by_doi(
            figshare_doi,
            proxy=proxy or "",
        )
        if fig_title and is_placeholder_or_blocked_title(article_dirname):
            _refresh_dir_from_html_or_title(raw_title=fig_title)
        if fig_cands:
            candidates = fig_cands
            diag.candidates = candidates
            diag.needs_browser = False
    evidence = DiscoveryEvidence()
    if tdm_res is not None and tdm_res.ok:
        if tdm_res.title and is_placeholder_or_blocked_title(article_dirname):
            _refresh_dir_from_html_or_title(raw_title=tdm_res.title)
        evidence.observe(
            "springer_tdm",
            tdm_res.synthetic_html,
            tdm_res.canonical_url,
            article_text=tdm_res.declaration_text,
        )
    if tdm_seed_candidates:
        candidates, _tdm_added = merge_seed_candidates(candidates, tdm_seed_candidates)
        diag.candidates = candidates
    evidence.observe(
        "publisher",
        html_content,
        effective_base,
        soup=getattr(diag, "_soup", None),
        article_text=getattr(diag, "_article_text", None),
    )

    # Check completeness: trigger browser rendering on partial hits (Fixing Issue #4)
    # H3: also force a browser render when the static page shows dynamic
    # signals (diag.needs_browser) but the candidate set is empty or the
    # evidence check still reports missing files. When the supplements
    # are already complete, do not force.
    is_inc, inc_reason = evidence.check(candidates)

    # P1 H-1: the OA mirror round runs BEFORE any browser fallback.
    # Mirrors are fetched over requests (cheap, seconds), while one
    # browser page load over the proxy takes 60-90s -- in round 3 the
    # browser retry ran first, hung, and the mirrors never ran at all
    # (#1: 13 files in R2, 0 in R3). Files reachable without a browser
    # are therefore collected first; the browser retry below only runs
    # for what the mirrors did not already cover, and only while its
    # own budget lasts.
    doi_val = (
        extract_doi(args.url_or_doi)
        or extract_doi(url)
        or extract_doi(effective_base)
        or extract_doi_from_html(html_content)
        or config.get("_last_api_doi")
    )
    def fetch_mirror(oa_url):
        return fetch_page_html(oa_url, session, play_cookies, args.headful,
                               proxy=proxy, tunnel_tracker=_TUNNEL_TRACKER,
                               browser_budget=browser_budget,
                               deadline=phase_deadline)

    mirrors = MirrorDiscovery(doi_val, not args.no_oa, resolve_oa_info, fetch_mirror, evidence)
    if html_content and hasattr(mirrors, "seed_seen_pages"):
        mirrors.seed_seen_pages([args.url_or_doi, url, effective_base])
    # P1 C: the mirror round is a page-load round -- it must not start
    # once the phase deadline has passed inside the publisher fetch
    # above (round 3: the phase died in a load and the next rounds
    # still launched loads until the runner killed the process). The
    # candidates found so far still reach the download loop below,
    # where download_with_recovery prints the graceful-stop line.
    if (args.oa or _discovery_retry_allowed(bool(candidates))) and (not candidates or is_inc or args.oa) and time.monotonic() < phase_deadline:
        known = {c.url for c in candidates}
        additions = [c for c in mirrors.discover() if c.url not in known]
        candidates = additions + candidates if args.oa else candidates + additions
    if mirrors.info and mirrors.info.title and is_placeholder_or_blocked_title(article_dirname):
        _refresh_dir_from_html_or_title(raw_title=mirrors.info.title)

    # P1-E2: seed from the Phase A candidate list left in this article
    # directory (separate Phase A process, same -o). Without this, a
    # Phase A timeout preserved candidates on disk that Phase B never
    # downloaded from (round 3: 348 candidates across 15 papers).
    # P1-E remainder: the loader also checks the sibling title
    # directories under the same output dir -- Phase A and Phase B can
    # resolve different titles, so the list often sits one directory
    # over from article_dir (final still wins over partial, corrupt
    # files still fall through to the next location).
    seed_candidates, seed_source = load_seed_candidates(article_dir)
    if seed_candidates:
        candidates, seeds_added = merge_seed_candidates(candidates, seed_candidates)
        if seeds_added:
            print(f"  [Info] Seeded {seeds_added} candidate(s) from Phase A "
                  f"candidate list ({seed_source}).")

    is_inc, inc_reason = evidence.check(candidates)
    needs_browser_retry = bool(diag.needs_browser) and (not candidates or is_inc)
    if _discovery_retry_allowed(bool(candidates)) and (not candidates or is_inc or needs_browser_retry) and not _initial_page_blocked and bool(html_content.strip()) and HAS_SCRAPLING and session and not args.browserskill and _browser_allowed():
        print(f"  Incomplete candidate set ({inc_reason}). Falling back to browser rendering (JS execution)...")
        html_content_browser, status_browser, final_url_browser = fetch_page_html(
            url, session, play_cookies, args.headful, force_browser=True, cdp_url=ws_cdp_url,
            proxy=proxy, tunnel_tracker=_TUNNEL_TRACKER,
            browser_budget=browser_budget,
            deadline=phase_deadline,
        )
        if html_content_browser:
            url = final_url_browser or url
            effective_base_b = extract_effective_base_url(html_content_browser, url)
            diag_b = find_all_candidates(html_content_browser, effective_base_b, original_url=args.url_or_doi)
            evidence.observe(
                "publisher",
                html_content_browser,
                effective_base_b,
                soup=getattr(diag_b, "_soup", None),
                article_text=getattr(diag_b, "_article_text", None),
            )
            seen_urls = {c.url for c in candidates}
            has_se_api = any(c.match_rule == "sciengine_open_api" for c in candidates)
            new_candidates = [
                c for c in diag_b.candidates
                if c.url not in seen_urls and not (has_se_api and c.extra_info.get("sciengine_attachment"))
            ]
            if new_candidates:
                candidates.extend(new_candidates)
                html_content = html_content_browser
                diag = diag_b
                print(f"  Found {len(new_candidates)} additional candidate(s) after browser rendering (total: {len(candidates)}).")
                _refresh_dir_from_html_or_title(new_html=html_content)

    is_inc, inc_reason = evidence.check(candidates)

    # Tier 3 (CDP Live Browser Probe): Only when CDP is explicitly requested via --cdp / --cdp-url
    # H3: needs_browser also forces the probe (same rule as above).
    needs_browser_retry = bool(diag.needs_browser) and (not candidates or is_inc)
    if _discovery_retry_allowed(bool(candidates)) and (args.cdp or args.cdp_url) and (not candidates or is_inc or needs_browser_retry) and not ws_cdp_url and HAS_SCRAPLING and not bsk_runtime.enabled and _browser_allowed():
        detected = discover_active_cdp_port()
        if detected:
            print(f"\n[Tier 3] Probing via running browser CDP session ({detected[0]})...")
            try:
                live_auto_c = extract_cdp_cookies(detected[0])
                if live_auto_c:
                    print(f"  [Tier 3] Injected {len(live_auto_c)} session cookies from browser into downloader.")
                    for c in live_auto_c:
                        session.cookies.set(
                            c.get("name", ""), c.get("value", ""),
                            domain=c.get("domain") or None, path=c.get("path", "/"),
                        )
                    play_cookies = merge_cookies(play_cookies, live_auto_c)
            except Exception:
                pass

            cdp_html, cdp_status, cdp_final = fetch_page_html(
                url, session, play_cookies, args.headful, force_browser=True, cdp_url=detected[0],
                proxy=proxy, tunnel_tracker=_TUNNEL_TRACKER,
                browser_budget=browser_budget,
                deadline=phase_deadline,
            )
            if cdp_html:
                cdp_base = extract_effective_base_url(cdp_html, cdp_final or url)
                cdp_diag = find_all_candidates(cdp_html, cdp_base, original_url=args.url_or_doi)
                evidence.observe(
                    "publisher",
                    cdp_html,
                    cdp_base,
                    soup=getattr(cdp_diag, "_soup", None),
                    article_text=getattr(cdp_diag, "_article_text", None),
                )
                if cdp_diag.candidates:
                    print(f"  ✓ Tier 3 CDP success! Found {len(cdp_diag.candidates)} supplementary file(s) via live browser.")
                    seen_urls = {c.url for c in candidates}
                    new_cands = [c for c in cdp_diag.candidates if c.url not in seen_urls]
                    candidates.extend(new_cands)
                    if not candidates:
                        candidates = list(cdp_diag.candidates)
                    diag = cdp_diag
                    html_content = cdp_html
                    effective_base = cdp_base
                    _refresh_dir_from_html_or_title(new_html=cdp_html)

    is_inc, inc_reason = evidence.check(candidates)

    # Tier 3-BSK (BrowserSkill Probe): If still no candidates/incomplete, probe via Tencent BrowserSkill
    # H3: needs_browser also forces the probe (same rule as above).
    needs_browser_retry = bool(diag.needs_browser) and (not candidates or is_inc)
    if _discovery_retry_allowed(bool(candidates)) and (not candidates or is_inc or needs_browser_retry) and bsk_runtime.enabled and _browser_allowed():
        print(f"\n[Tier 3-BSK] Probing via Tencent BrowserSkill (bsk)...")
        try:
            bsk_html, bsk_status, bsk_final = fetch_page_via_browserskill(
                url,
                timeout=browser_budget.attempt_timeout(),
                browser=getattr(args, "bsk_browser", None),
                tab_id=getattr(args, "bsk_tab", None),
                runtime=bsk_runtime,
            )
            if bsk_html and not page_fetch_is_failure(bsk_html, bsk_status):
                bsk_base = extract_effective_base_url(bsk_html, bsk_final or url)
                bsk_diag = find_all_candidates(bsk_html, bsk_base, original_url=args.url_or_doi)
                evidence.observe(
                    "publisher",
                    bsk_html,
                    bsk_base,
                    soup=getattr(bsk_diag, "_soup", None),
                    article_text=getattr(bsk_diag, "_article_text", None),
                )
                if bsk_diag.candidates:
                    print(f"  ✓ Tier 3-BSK success! Found {len(bsk_diag.candidates)} supplementary file(s) via BrowserSkill.")
                    seen_urls = {c.url for c in candidates}
                    new_cands = [c for c in bsk_diag.candidates if c.url not in seen_urls]
                    candidates.extend(new_cands)
                    if not candidates:
                        candidates = list(bsk_diag.candidates)
                    diag = bsk_diag
                    html_content = bsk_html
                    effective_base = bsk_base
                    url = bsk_final or url
                    _refresh_dir_from_html_or_title(new_html=bsk_html)
        except Exception as e_bsk:
            if bsk_runtime.browser or bsk_runtime.tab_id:
                raise
            print(f"  [Tier 3-BSK] Notice: {e_bsk}")

    is_inc, inc_reason = evidence.check(candidates)

    _tier_file_count = len(set(api_files or []) | set(cdn_files or []))
    _tier_already_satisfied = (
        _tier_file_count > 0
        and not api_missing_mmcs
        and not evidence.tables
        and (not evidence.files or _tier_file_count >= evidence.files)
    )
    _need_auto_browser = (not _tier_already_satisfied) and (
        is_inc
        or (
            not candidates
            and (
                _initial_page_blocked
                or not html_content
                or len(html_content.strip()) < 2500
                or bool(getattr(diag, "needs_browser", False))
            )
        )
    )
    if _need_auto_browser and _discovery_retry_allowed(bool(candidates)) and _browser_allowed():
        def _try_auto_bsk():
            try:
                if not check_browserskill_status(timeout=1.5).get("ready"):
                    return None
                if hasattr(bsk_runtime, "enabled"):
                    bsk_runtime.enabled = True
                print("\n[Tier 3-Auto] Connected BrowserSkill (bsk) detected; retrying via live browser session...")
                _bh, _bs, _bf = fetch_page_via_browserskill(
                    url,
                    timeout=browser_budget.attempt_timeout(),
                    runtime=bsk_runtime,
                )
                return _bh, _bs, _bf, None
            except Exception as _exc:
                print(f"  [Tier 3-Auto:BSK] Notice: {_exc}")
                return None

        def _try_auto_cdp():
            try:
                detected = discover_active_cdp_port()
                if not detected:
                    return None
                _cdp_ep = detected[0]
                print(f"\n[Tier 3-Auto] Active Chrome CDP detected at {_cdp_ep}; retrying via live browser...")
                _cdp_c = []
                try:
                    _cdp_c = extract_cdp_cookies(_cdp_ep) or []
                    if _cdp_c:
                        if session:
                            for _ck in _cdp_c:
                                session.cookies.set(_ck.get("name"), _ck.get("value"), domain=_ck.get("domain") or None, path=_ck.get("path", "/"))
                        if isinstance(play_cookies, list):
                            play_cookies[:] = merge_cookies(play_cookies, _cdp_c)
                except Exception:
                    _cdp_c = []
                _ch, _cs, _cf = fetch_page_html(
                    url,
                    session,
                    play_cookies,
                    args.headful,
                    force_browser=True,
                    cdp_url=detected[1] or _cdp_ep,
                    proxy=proxy,
                    tunnel_tracker=_TUNNEL_TRACKER,
                    browser_budget=browser_budget,
                    deadline=phase_deadline,
                )
                return _ch, _cs, _cf, None
            except Exception as _exc:
                print(f"  [Tier 3-Auto:CDP] Notice: {_exc}")
                return None

        def _try_auto_headful():
            nonlocal effective_headful, effective_real_chrome
            _rc = effective_real_chrome or has_system_chrome()
            print(f"\n[Tier 3-Auto] Launching standalone headful Chrome fallback (real_chrome={_rc}, network_idle=False)...")
            try:
                _hh, _hs, _hu = fetch_page_html(
                    url,
                    None,
                    play_cookies,
                    True,
                    force_browser=False,
                    cdp_url=None,
                    proxy=proxy,
                    tunnel_tracker=_TUNNEL_TRACKER,
                    browser_budget=browser_budget,
                    deadline=phase_deadline,
                    real_chrome=_rc,
                )
            except Exception as _exc:
                print(f"  [Tier 3-Auto:Headful] Notice: {_exc}")
                return None
            if _hh and not page_fetch_is_failure(_hh, _hs):
                effective_headful = True
                effective_real_chrome = _rc
            return _hh, _hs, _hu, None

        def _evaluate_auto_page(cand_html, cand_status, cand_url, extra_cookies, mode_name):
            nonlocal url, html_content, effective_base, candidates, diag, is_inc, inc_reason
            if not cand_html or page_fetch_is_failure(cand_html, cand_status):
                return False, False
            if extra_cookies and isinstance(play_cookies, list):
                play_cookies[:] = merge_cookies(play_cookies, extra_cookies)
            _u = cand_url or url
            _base = extract_effective_base_url(cand_html, _u)
            _d = find_all_candidates(cand_html, _base, original_url=args.url_or_doi)
            if not _d.candidates and (is_gsa_or_gsw_target(args.url_or_doi) or is_gsa_or_gsw_target(_u)):
                _gsa_c, _gsa_t = discover_gsa_figshare_candidates(
                    args.url_or_doi if is_gsa_or_gsw_target(args.url_or_doi) else _u,
                    proxy=proxy or "",
                    crossref_email=str(config.get("crossref_email") or config.get("unpaywall_email") or ""),
                )
                if _gsa_t and is_placeholder_or_blocked_title(article_dirname):
                    _refresh_dir_from_html_or_title(raw_title=_gsa_t)
                if _gsa_c:
                    _d.candidates = _gsa_c
            _refresh_dir_from_html_or_title(new_html=cand_html)
            evidence.observe(
                "publisher",
                cand_html,
                _base,
                soup=getattr(_d, "_soup", None),
                article_text=getattr(_d, "_article_text", None),
            )
            _seen = {c.url for c in candidates}
            _new = [c for c in _d.candidates if c.url not in _seen]
            if _new or not candidates:
                candidates.extend(_new)
                if not candidates:
                    candidates = list(_d.candidates)
                diag = _d
                diag.candidates = candidates
                html_content = cand_html
                effective_base = _base
                url = _u
                is_inc, inc_reason = evidence.check(candidates)
                if _new:
                    print(f"  ✓ {mode_name} success! Found {len(_new)} supplementary file(s) (total: {len(candidates)}).")
                return bool(candidates and not is_inc), bool(_new)
            if not html_content:
                html_content = cand_html
                effective_base = _base
                url = _u
                return False, True
            return False, False

        run_auto_browser_recovery(
            need_recovery=_need_auto_browser,
            retry_allowed=_discovery_retry_allowed(bool(candidates)) and time.monotonic() < phase_deadline,
            browser_allowed_fn=_browser_allowed,
            try_bsk_fn=_try_auto_bsk,
            try_cdp_fn=_try_auto_cdp,
            try_headful_fn=_try_auto_headful,
            evaluate_fn=_evaluate_auto_page,
            bsk_enabled=(not getattr(args, "no_bsk", False)) and (not getattr(args, "browserskill", False)) and not bsk_runtime.enabled,
            cdp_enabled=(not getattr(args, "no_cdp", False)) and (not ws_cdp_url),
            headful_enabled=(not effective_headful) and (not getattr(args, "no_auto_headful", False)) and has_gui_display(),
        )
        is_inc, inc_reason = evidence.check(candidates)

    if not candidates and doi_val and _discovery_retry_allowed(False) and time.monotonic() < phase_deadline:
        alt_chooser_urls = get_alternate_chooser_urls(
            doi=doi_val,
            html_str="",
            exclude_urls=[args.url_or_doi, url, final_url] + _tried_chooser_urls,
            seed_urls=_chooser_seed_urls,
            proxy=proxy or "",
            crossref_email=str(config.get("crossref_email") or config.get("unpaywall_email") or ""),
        )
        for alt_url in alt_chooser_urls[:2]:
            if time.monotonic() >= phase_deadline:
                break
            alt_budget = ensure_phase_browser_budget(
                browser_budget,
                phase_deadline=phase_deadline,
                explicit_budget=getattr(args, "browser_fallback_budget", None),
            )
            print(f"\n[chooser-alt] Primary publisher yielded 0 candidates; trying alternate DOI host: {alt_url}")
            alt_html, alt_status, alt_final = fetch_page_html(
                alt_url,
                session,
                play_cookies,
                args.headful or effective_headful,
                cdp_url=ws_cdp_url,
                use_bsk=getattr(args, "browserskill", False),
                bsk_browser=getattr(args, "bsk_browser", None),
                bsk_runtime=bsk_runtime,
                bsk_tab=getattr(args, "bsk_tab", None),
                proxy=proxy,
                tunnel_tracker=_TUNNEL_TRACKER,
                browser_budget=alt_budget,
                deadline=phase_deadline,
                real_chrome=effective_real_chrome,
            )
            if (not alt_html or page_fetch_is_failure(alt_html, alt_status)) and (not alt_budget.exhausted) and time.monotonic() < phase_deadline:
                if (not getattr(args, "no_bsk", False)) and check_browserskill_status(timeout=1.5).get("ready"):
                    try:
                        alt_html, alt_status, alt_final = fetch_page_via_browserskill(
                            alt_url,
                            timeout=alt_budget.attempt_timeout(),
                            runtime=bsk_runtime,
                        )
                    except Exception:
                        alt_html = ""
                if (not alt_html or page_fetch_is_failure(alt_html, alt_status)) and (not getattr(args, "no_auto_headful", False)) and has_gui_display() and time.monotonic() < phase_deadline:
                    _rc_alt = effective_real_chrome or has_system_chrome()
                    alt_html, alt_status, alt_final = fetch_page_html(
                        alt_url,
                        None,
                        play_cookies,
                        True,
                        force_browser=False,
                        cdp_url=None,
                        proxy=proxy,
                        tunnel_tracker=_TUNNEL_TRACKER,
                        browser_budget=alt_budget,
                        deadline=phase_deadline,
                        real_chrome=_rc_alt,
                    )
                    if alt_html and not page_fetch_is_failure(alt_html, alt_status):
                        effective_headful = True
                        effective_real_chrome = _rc_alt
            if not alt_html or page_fetch_is_failure(alt_html, alt_status):
                continue
            alt_u = alt_final or alt_url
            alt_base = extract_effective_base_url(alt_html, alt_u)
            alt_diag = find_all_candidates(alt_html, alt_base, original_url=args.url_or_doi)
            alt_cands = list(alt_diag.candidates or [])
            if not alt_cands and (is_gsa_or_gsw_target(alt_u) or is_gsa_or_gsw_target(args.url_or_doi)):
                _gsa_c, _gsa_t = discover_gsa_figshare_candidates(
                    alt_u,
                    proxy=proxy or "",
                    crossref_email=str(config.get("crossref_email") or config.get("unpaywall_email") or ""),
                )
                if _gsa_t and is_placeholder_or_blocked_title(article_dirname):
                    _refresh_dir_from_html_or_title(raw_title=_gsa_t)
                if _gsa_c:
                    alt_cands = _gsa_c
            if alt_cands:
                candidates = alt_cands
                diag = alt_diag
                diag.candidates = candidates
                html_content = alt_html
                effective_base = alt_base
                url = alt_u
                _refresh_dir_from_html_or_title(new_html=alt_html)
                evidence.observe(
                    "publisher",
                    alt_html,
                    alt_base,
                    soup=getattr(alt_diag, "_soup", None),
                    article_text=getattr(alt_diag, "_article_text", None),
                )
                print(f"  ✓ [chooser-alt] Found {len(candidates)} candidate(s) on {alt_u}")
                break

    if not candidates:
        if pii and not args.skip_cdn and not args.list_only:
            page_mmcs = {int(m.group(1)) for m in MMC_NUM_REGEX.finditer(html_content)}
            if page_mmcs:
                print(f"  Page text/components reference MMC file(s) {sorted(page_mmcs)}. Probing CDN...")
                cdn_extras = try_elsevier_cdn_brute_force(
                    pii, article_dir,
                    max_mmc=args.max_mmc,
                    max_consecutive_misses=args.max_misses,
                    known_mmcs=page_mmcs,
                    deadline=phase_deadline,
                )
                if cdn_extras:
                    try:
                        title = ((mirrors.info.title if mirrors.info else None) or config.get("_last_api_title")
                             or _quick_title_lookup(doi, url, allow_oa=False))
                        if title:
                            _refresh_dir_from_html_or_title(raw_title=title)
                    except Exception:
                        pass
                    print(f"\n✓ Done: {len(cdn_extras)} files downloaded via targeted CDN probe to {os.path.abspath(article_dir)}")
                    return

        preserved_count = 0
        if api_files or cdn_files:
            # P1-F: confirm each Tier A / Tier 0 file by name instead
            # of the vague "Preserved ..." line.
            preserved_count = print_tier_preserved_files(api_files, cdn_files, article_dir)
        print("  No supplementary links found in HTML.")
        # P1 C: say so explicitly when the phase died inside a page
        # load with nothing found -- otherwise a run killed by the
        # budget looks identical to a paper with no supplements, and
        # the graceful-stop line never appears (round 3: 0 times).
        if time.monotonic() >= phase_deadline:
            print(f"  [Warning] Phase timeout ({phase_timeout:g}s budget) reached; "
                  f"no candidates were found before the budget ran out.")
        if diag.incomplete_reason:
            print(f"  [Diagnostic] {diag.incomplete_reason}")
        if not (api_files or cdn_files) and html_content and re.search(
            r"附表|附录表|补充表|supplementary\s+tables?", html_content, re.IGNORECASE
        ):
            print("  [Diagnostic] Page mentions supplementary tables without external download links; tables may be embedded in the main article PDF (extract via --pdf).")
        if diag.excluded_links:
            print(f"  [Diagnostic] Evaluated and excluded {len(diag.excluded_links)} links (figures/references/anchors).")
        if pii and not args.list_only and not args.skip_cdn and not (api_files or cdn_files):
            print("  (CDN brute-force also found nothing — this paper may have no supplements.)")
        if preserved_count:
            # P1-G2: emit countable Done line after all warnings/diagnostics
            # so downstream parsers see it as the final completion summary.
            print(preserved_done_line(preserved_count, article_dir))
        if (api_files or cdn_files) and args.convert_markdown:
            convert_directory_supplements(article_dir)
        return

    def _repo_bsk_fetch(repo_url: str):
        if bsk_runtime.enabled or (not getattr(args, "no_bsk", False) and check_browserskill_status(timeout=1.0).get("ready")):
            return fetch_page_via_browserskill(
                repo_url,
                timeout=min(35.0, max(10.0, phase_deadline - time.monotonic())),
                runtime=bsk_runtime,
            )
        return "", None, repo_url

    _repo_browser = RepoBrowserSession(
        play_cookies=play_cookies,
        headful=bool(args.headful or effective_headful or (not getattr(args, "no_auto_headful", False) and has_gui_display())),
        real_chrome=bool(effective_real_chrome or has_system_chrome()),
        cdp_url=ws_cdp_url,
        proxy=proxy,
        budget=browser_budget,
        phase_deadline=phase_deadline,
        explicit_budget=getattr(args, "browser_fallback_budget", None),
        bsk_fetch=_repo_bsk_fetch,
        allow_auto_headful=bool((not getattr(args, "no_auto_headful", False)) and has_gui_display()),
    )
    try:
        candidates = expand_repository_candidates(candidates, proxy=proxy, browser_fetch=_repo_browser.fetch)
    finally:
        _repo_browser.close()
    # P1-B: tiers / mirrors can re-discover the same file under another URL
    # (Springer vs PMC, :443 vs plain); download it once.
    candidates = dedupe_candidates(candidates)
    # Skip candidates whose filename is already validly downloaded on disk by Tier A/Tier 0
    # (prevents OA/PMC mirrors from re-downloading mmc1.pdf as mmc1_2.pdf).
    verified_tier_keys = set()
    for _tp in list(api_files or []) + list(cdn_files or []):
        if not _tp:
            continue
        _tname = os.path.basename(_tp)
        _resolved_tp = _tp if os.path.exists(_tp) else os.path.join(article_dir, _tname)
        if os.path.exists(_resolved_tp):
            try:
                _ok, _ = validate_downloaded_file(_resolved_tp)
            except Exception:
                _ok = False
            if _ok:
                _tk = filename_dedup_key(_tname)
                if _tk is not None:
                    verified_tier_keys.add(_tk)
    if verified_tier_keys:
        filtered_cands = []
        skipped_tier = []
        for _cand in candidates:
            _ck_list = [
                filename_dedup_key(getattr(_cand, "filename", "") or ""),
                filename_dedup_key(extract_filename_from_url(getattr(_cand, "url", "") or "")),
            ]
            if any(_ck is not None and _ck in verified_tier_keys for _ck in _ck_list):
                skipped_tier.append(_cand)
            else:
                filtered_cands.append(_cand)
        if skipped_tier:
            print(f"  [Info] Skipped {len(skipped_tier)} duplicate candidate(s) already verified by Tier A/CDN.")
            candidates = filtered_cands
            if not candidates:
                preserved_count = print_tier_preserved_files(api_files, cdn_files, article_dir)
                if preserved_count:
                    print(preserved_done_line(preserved_count, article_dir))
                if (api_files or cdn_files) and args.convert_markdown:
                    convert_directory_supplements(article_dir)
                return
    # P1-CE: download in priority order (real supplement files first,
    # external/repository pages last); the sort is lossless, so the list
    # below is the order downloads will be attempted in.
    discovery_order = list(candidates)
    candidates = sort_candidates_by_priority(candidates)
    diag.candidates = candidates
    diag.is_incomplete, diag.incomplete_reason = evidence.check(candidates)

    print(f"  Found {len(candidates)} potential supplementary file(s):")
    for i, cand in enumerate(candidates, 1):
        print(f"    [{i}] {cand.filename}")
        print(f"        URL:     {cand.url}")
        if cand.link_text:
            print(f"        Text:    {cand.link_text}")
        print(f"        Section: {cand.section} | Rule: {cand.match_rule}")
    if candidates != discovery_order:
        print("  [Info] Candidates reordered by priority for download "
              "(real supplement files first, external pages last).")

    if evidence.describe():
        print(f"  [Info] {evidence.describe()}")
    if diag.is_incomplete:
        print(f"  [Warning] Result may be incomplete: {diag.incomplete_reason}")

    if args.list_only:
        return

    # Download files
    os.makedirs(article_dir, exist_ok=True)
    print(f"\n  Downloading {len(candidates)} file(s)...")
    # H8: no separate transport exists at this call site -- download_file
    # already cascades requests -> Scrapling -> BrowserSkill ->
    # StealthySession -> curl internally, so there is no distinct
    # retry_download to wire in. A transient failure therefore retries
    # the same download once, with backoff (max_retries=1); a bare
    # None/False with no reason is not retried.
    stealth_session_holder = {"session": None, "visited_origins": set()}

    def _download_candidate_with_reason(cand):
        err_info = {}
        res = download_file(
            cand,
            article_dir,
            session,
            play_cookies,
            bsk_runtime=bsk_runtime,
            referer=cand.source_url or url,
            proxy=proxy,
            tunnel_tracker=_TUNNEL_TRACKER,
            stealth_session_holder=stealth_session_holder,
            deadline=phase_deadline,
            error_out=err_info,
            headful=effective_headful,
            real_chrome=effective_real_chrome,
        )
        if res:
            return res
        if time.monotonic() < phase_deadline:
            fallback_routes = []
            alt_cdn = (getattr(cand, "extra_info", None) or {}).get("alt_cdn_url")
            if alt_cdn and alt_cdn != cand.url:
                fallback_routes.append((alt_cdn, proxy))
            fallback_routes.extend(iter_download_fallback_routes(cand.url, proxy=proxy))
            for route_url, route_px in fallback_routes:
                alt_res = download_file(
                    clone_candidate_with_url(cand, route_url),
                    article_dir,
                    session,
                    play_cookies,
                    bsk_runtime=bsk_runtime,
                    referer=cand.source_url or url,
                    proxy=route_px,
                    tunnel_tracker=_TUNNEL_TRACKER,
                    stealth_session_holder=stealth_session_holder,
                    deadline=phase_deadline,
                    error_out={},
                    headful=effective_headful,
                    real_chrome=effective_real_chrome,
                )
                if alt_res:
                    return alt_res
        return None, err_info.get("reason") or "download failed"

    try:
        successful, attempted = download_with_recovery(
            candidates,
            _download_candidate_with_reason,
            mirrors, expand_repository_candidates, max_retries=1, deadline=phase_deadline)
    finally:
        shared_stealth = stealth_session_holder.get("session")
        if shared_stealth is not None:
            try:
                close_managed_stealthy_session(
                    shared_stealth,
                    profile_dir=stealth_session_holder.get("profile_dir"),
                    use_context_manager=False,
                )
            except Exception:
                pass
            stealth_session_holder["session"] = None
            stealth_session_holder["profile_dir"] = None

    success_count = len(successful)
    _seen_success_keys = set()
    for _sc in successful:
        for _sn in (getattr(_sc, "filename", "") or "", extract_filename_from_url(getattr(_sc, "url", "") or "")):
            _sk = filename_dedup_key(_sn)
            if _sk is not None:
                _seen_success_keys.add(_sk)
    tier_cands = []
    _seen_tier_names = set()
    for _tp in list(api_files or []) + list(cdn_files or []):
        if not _tp:
            continue
        _tname = os.path.basename(_tp)
        if _tname in _seen_tier_names:
            continue
        _seen_tier_names.add(_tname)
        _tkey = filename_dedup_key(_tname)
        if _tkey is not None and _tkey in _seen_success_keys:
            continue
        _resolved_tp = _tp if os.path.exists(_tp) else os.path.join(article_dir, _tname)
        if os.path.exists(_resolved_tp):
            tier_cands.append(Candidate(
                url=f"file://{os.path.abspath(_resolved_tp)}",
                filename=_tname,
                link_text=_tname,
                section="tier_cdn",
                match_rule="tier_api_or_cdn",
            ))
    incomplete, reason = evidence.check(list(successful) + tier_cands)
    if incomplete:
        print(f"  [Warning] Downloaded set remains incomplete: {reason}")

    # Check if page text references additional MMCs not in candidate URLs
    extra_cdn_files = []
    # P1-CE: the extra CDN probe is a new stage, not part of the download
    # loop; skip it once the phase budget is gone.
    if time.monotonic() >= phase_deadline:
        print(f"  [Warning] Phase timeout ({phase_timeout:g}s budget) reached; "
              f"skipping extra CDN probe.")
    elif pii and not args.skip_cdn and not args.list_only:
        page_mmcs = {int(m.group(1)) for m in MMC_NUM_REGEX.finditer(html_content)}
        downloaded_mmcs = set()
        manifest = load_download_manifest(article_dir)
        for k, v in manifest.items():
            for s in (k, manifest_entry_url(v)):
                m = MMC_NUM_REGEX.search(s)
                if m:
                    downloaded_mmcs.add(int(m.group(1)))
        if os.path.exists(article_dir):
            for f in os.listdir(article_dir):
                # Skip dotfiles: H9 temp files (and the manifest) are
                # never downloaded files, even if a hard kill left one.
                if f.startswith("."):
                    continue
                m_f = MMC_NUM_REGEX.search(f)
                if m_f:
                    downloaded_mmcs.add(int(m_f.group(1)))
        missing_mmcs = page_mmcs - downloaded_mmcs
        if missing_mmcs:
            print(f"  Page text mentions additional MMC file(s) {sorted(missing_mmcs)}; probing CDN...")
            extra_cdn_files = try_elsevier_cdn_brute_force(
                pii, article_dir,
                max_mmc=args.max_mmc,
                max_consecutive_misses=args.max_misses,
                known_mmcs=missing_mmcs,
                deadline=phase_deadline,
            )
            if extra_cdn_files:
                success_count += len(extra_cdn_files)

    try:
        if is_placeholder_or_blocked_title(article_dirname):
            title = ((mirrors.info.title if mirrors.info else None) or config.get("_last_api_title")
                             or _quick_title_lookup(doi, url, allow_oa=False))
            if title:
                _refresh_dir_from_html_or_title(raw_title=title)
    except Exception:
        pass

    # P1-G remainder: Tier A / Tier 0 files downloaded before the
    # candidate loop never entered success_count / total_target, so a
    # run that got everything via Tier 0 (round-3 #13: 11/11) still
    # printed "✓ Done: 0/N" once any candidate existed. Fold the
    # on-disk-verified tier files into both sides -- the same
    # convention as extra_cdn_files above: a file the tool obtained
    # counts once as a target, too. Files the candidate loop already
    # counted are excluded by count_tier_files_on_disk, so nothing is
    # counted twice. The denominator stays honest: it counts distinct
    # files pursued (candidates attempted + tier files obtained), never
    # an invented page-completeness total.
    tier_count = count_tier_files_on_disk(api_files, cdn_files, article_dir, successful)
    if tier_count:
        success_count += tier_count
        print(f"  [Info] {tier_count} Tier A/CDN file(s) downloaded earlier "
              f"count toward the Done total.")

    total_target = attempted + len(extra_cdn_files) + tier_count
    print(f"\n✓ Done: {success_count}/{total_target} files downloaded to {os.path.abspath(article_dir)}")

    # Step 5: Optional MarkItDown conversion
    if getattr(args, "convert_markdown", False):
        print("\n  [Post-Processing] Converting downloaded supplements to Markdown via Microsoft MarkItDown...")
        converted = convert_directory_supplements(article_dir)
        print(f"  Converted {len(converted)} file(s) to Markdown sidecars.")



if __name__ == "__main__":
    main()
