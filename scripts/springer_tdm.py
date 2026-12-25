#!/usr/bin/env python3
"""
Springer Nature Full Text API (TDM) Fast Channel for Springer Nature Papers
(10.1007, BMC 10.1186, Nature 10.1038, and sibling prefixes)
===================================================================
Reference implementation inspired by Rimagination/scansci-pdf's Springer TDM lane
(`scansci_pdf/sources/springer_tdm.py`), adapted for supplementary material
discovery and direct CDN download without launching a browser.

How it works:
  1. Queries Springer Nature Full Text API (TDM) JATS XML endpoint:
       https://api.springernature.com/xmldata/jats?q=doi:"10.1007/..."&p=1&s=1&api_key=...
     (with optional fallback to https://api.springernature.com/openaccess/jats
     when an OA-only key receives HTTP 403 / empty records on OA content).
  2. Parses the returned JATS / BITS full-text XML to extract:
       - Article / chapter title (for output folder naming)
       - Electronic Supplementary Material (<supplementary-material>,
         <inline-supplementary-material>, <media> with MOESM/ESM references)
       - External repository links (<ext-link>, <uri>) in Data Availability /
         Supplementary sections (excluding <ref-list> citations)
       - Cross-reference table labels (<xref ref-type="supplementary-material">)
       - Full-text declaration text (excluding <ref-list>) for DiscoveryEvidence
  3. Resolves relative MediaObjects filenames to direct Springer CDN URLs:
       https://static-content.springer.com/esm/{art|chp}%3A{encoded_doi}/MediaObjects/{filename}
     which download directly over plain HTTP without cookies or a browser.

Entitlement follows the institution (free API key from https://dev.springernature.com/,
affiliated via institutional email / ORCID; premium keys "key/metric" work identically).
Without a key or entitlement, this channel degrades cleanly to the standard pipeline.
"""

from __future__ import annotations

import argparse
import html as _html
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

# Ensure sibling scripts can be imported when executed directly as a CLI.
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

from oa_resolver import extract_doi  # noqa: E402
from supp_finder import (  # noqa: E402
    Candidate,
    REPO_OR_COMPONENT_DOI_PATTERN,
    SUPP_KEYWORD_PATTERN,
    _normalize_url_for_dedup,
    check_data_extension,
    configure_session_direct,
    declared_file_count,
    extract_article_title,
    extract_filename_from_url,
    is_article_figure_url,
    is_excluded_url,
    is_explicit_supp_table,
    load_local_skill_config,
    normalize_bare_doi_url,
    sanitize_filename,
    supplementary_table_ids,
)

SPRINGER_TDM_URL = "https://api.springernature.com/xmldata/jats"
SPRINGER_OA_JATS_URL = "https://api.springernature.com/openaccess/jats"

# Known paywalled article (Math. Ann., same probe DOI as scansci-pdf) used to
# verify whether an API key carries institutional TDM full-text entitlement.
SPRINGER_ENTITLEMENT_PROBE_DOI = "10.1007/s00208-025-03286-4"

# DOI prefixes served by the Springer Nature TDM / Open Access Full Text
# APIs. Aligned with zotero-table-extractor's _SPRINGER_NATURE_DOI_PREFIXES:
# BMC (10.1186, all OA) and Nature (10.1038) supplementary material is
# reachable via API + CDN without a browser, instead of the publisher page
# route that hits Cloudflare Turnstile interstitials.
SPRINGER_NATURE_DOI_PREFIXES = (
    "10.1007/",
    "10.1186/",
    "10.1038/",
    "10.1023/",
    "10.1057/",
    "10.1140/",
    "10.1365/",
    "10.1065/",
    "10.1557/",
    "10.1134/",
    "10.1245/",
    "10.2165/",
    "10.3758/",
)

_DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

_UNICODE_DASH_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212\ufe58\ufe63\uff0d]")
_SPRINGER_DOI_TRAILING_SUFFIX_RE = re.compile(
    r"(?:/(?:tables?|figures?|media|metrics|references|fulltext(?:\.html)?|pdf|epdf)(?:/[^/?#]*)?|\.(?:pdf|html?|xml))+$",
    re.IGNORECASE,
)
_CHAPTER_DOI_RE = re.compile(r"^10\.1007/978-[^/]+_\d+$", re.IGNORECASE)
_MOESM_TOKEN_RE = re.compile(r"(?:^|[^a-z0-9])(?:moesm\d+|esm[-_]?\d*|_esm(?:\.[a-z0-9]+|$))", re.IGNORECASE)
_SUPP_MENTION_RE = re.compile(
    r"(?:"
    r"\belectronic\s+supplementary\b"
    r"|\bsupplementary\s+(?:material|materials|information|info|data|dataset|datasets|files?|tables?|figures?|notes?|methods?|code|appendix|appendices|document|documents)\b"
    r"|\bsupplemental\s+(?:material|materials|information|info|data|dataset|datasets|files?|tables?|figures?|appendix|appendices)\b"
    r"|\bsupporting\s+(?:information|material|materials|data|files?|tables?)\b"
    r"|\badditional\s+files?\b"
    r"|\bonline\s+resources?\s*\d*\b"
    r"|\bsource\s+data\b"
    r"|\bmoesm\d+\b"
    r"|\besm\s*\d+\b"
    r"|\bappendix\s+(?:table|file|data|s?\d+|[a-z]\b)"
    r"|补充材料|补充文件|补充数据|附表|附录表|附加文件"
    r")",
    re.IGNORECASE,
)

_REPO_HOSTS = (
    "figshare.com",
    "figstatic.com",
    "zenodo.org",
    "datadryad.org",
    "osf.io",
    "sciencebase.gov",
    "data.mendeley.com",
    "pangaea.de",
    "dataverse.harvard.edu",
    "diva-portal.org",
    "4tu.nl",
    "data.4tu.nl",
    "codeocean.com",
    "scidb.cn",
)

_MIME_SUBTYPE_TO_EXT = {
    "vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "xlsx": ".xlsx",
    "vnd.ms-excel": ".xls",
    "xls": ".xls",
    "vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "docx": ".docx",
    "msword": ".doc",
    "doc": ".doc",
    "vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "pptx": ".pptx",
    "vnd.ms-powerpoint": ".ppt",
    "ppt": ".ppt",
    "pdf": ".pdf",
    "zip": ".zip",
    "x-zip-compressed": ".zip",
    "gzip": ".gz",
    "x-gzip": ".gz",
    "x-tar": ".tar",
    "x-7z-compressed": ".7z",
    "x-rar-compressed": ".rar",
    "csv": ".csv",
    "tab-separated-values": ".tsv",
    "tsv": ".tsv",
    "plain": ".txt",
    "txt": ".txt",
    "json": ".json",
    "xml": ".xml",
    "mp4": ".mp4",
    "mpeg": ".mpg",
    "quicktime": ".mov",
    "x-msvideo": ".avi",
    "webm": ".webm",
}

_DATA_SECTION_TITLE_RE = re.compile(
    r"(?:supplementary|supplemental|supporting|additional\s+file|electronic\s+supplementary|"
    r"data\s+availability|availability\s+of\s+data|code\s+availability|appendix|online\s+resource|"
    r"source\s+data|extended\s+data)",
    re.IGNORECASE,
)


@dataclass
class SpringerTDMResult:
    """Result of a Springer Nature Full Text API (TDM) query and JATS/BITS parse."""

    doi: str = ""
    status: str = "no_key"
    endpoint: str = ""
    title: str = ""
    is_chapter: bool = False
    canonical_url: str = ""
    xml_text: str = ""
    declaration_text: str = ""
    synthetic_html: str = ""
    candidates: List[Candidate] = field(default_factory=list)
    unresolved_supp_elements: int = 0
    mentions_supplements: bool = False
    elapsed_seconds: float = 0.0
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _redact_secret(text: Any, secret: str = "") -> str:
    s = str(text or "")
    if secret and secret in s:
        s = s.replace(secret, "***")
    s = re.sub(r"(api_key=)[^&\s]+", r"\1***", s, flags=re.IGNORECASE)
    return s


def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _get_href_attr(elem: ET.Element) -> str:
    for k, v in (elem.attrib or {}).items():
        if _local_name(k) == "href" and v:
            return str(v).strip()
    return ""


def _iter_clean_text(elem: Optional[ET.Element]) -> str:
    if elem is None:
        return ""
    raw = " ".join(t.strip() for t in elem.itertext() if t and t.strip())
    return re.sub(r"\s+", " ", raw).strip()


def _infer_ext_from_mime(mimetype: str = "", mime_subtype: str = "") -> str:
    sub = (mime_subtype or "").strip().lower().split(";")[0]
    if sub in _MIME_SUBTYPE_TO_EXT:
        return _MIME_SUBTYPE_TO_EXT[sub]
    mt = (mimetype or "").strip().lower().split(";")[0]
    if "/" in mt:
        sub2 = mt.split("/", 1)[1].strip()
        if sub2 in _MIME_SUBTYPE_TO_EXT:
            return _MIME_SUBTYPE_TO_EXT[sub2]
    if mt in _MIME_SUBTYPE_TO_EXT:
        return _MIME_SUBTYPE_TO_EXT[mt]
    return ""


def extract_springer_nature_doi(doi_or_url: str) -> Optional[str]:
    """Extract and normalize a Springer Nature DOI from raw DOI or URL, else None.

    Accepts every prefix in SPRINGER_NATURE_DOI_PREFIXES (10.1007 articles
    and chapters, BMC 10.1186, Nature 10.1038, ...). A publisher URL only
    qualifies when it embeds the DOI (e.g. link.springer.com/article/10.1007/...);
    a bare nature.com/articles/<slug> URL carries no DOI to query the API with.
    """
    if not doi_or_url:
        return None
    text = str(doi_or_url).strip()
    if not text:
        return None
    text = _UNICODE_DASH_RE.sub("-", text)
    text = re.sub(r"^doi:\s*", "", text, flags=re.IGNORECASE)
    # Strip query / fragment before DOI regex so trailing tokens don't stick.
    cleaned = urllib.parse.unquote(text).split("#", 1)[0].split("?", 1)[0]
    doi = extract_doi(cleaned)
    if not doi:
        return None
    doi = _UNICODE_DASH_RE.sub("-", doi).strip().rstrip(".,;)>]/\"'")
    doi = _SPRINGER_DOI_TRAILING_SUFFIX_RE.sub("", doi).rstrip("/")
    lower = doi.lower()
    for prefix in SPRINGER_NATURE_DOI_PREFIXES:
        if lower.startswith(prefix):
            suffix = doi[len(prefix):].strip("/")
            if not suffix:
                return None
            return f"{prefix}{suffix}"
    return None


def is_springer_nature_target(doi_or_url: str) -> bool:
    """Return True when *doi_or_url* identifies a Springer Nature work."""
    return extract_springer_nature_doi(doi_or_url) is not None


# Backwards-compatible aliases (pre-prefix-alignment names).
extract_springer_1007_doi = extract_springer_nature_doi
is_springer_1007_target = is_springer_nature_target


def build_springer_esm_cdn_url(
    doi: str,
    raw_href: str,
    is_chapter: bool = False,
) -> Tuple[str, str]:
    """Resolve a JATS/BITS supplementary href into (primary_url, alternate_cdn_url).

    Relative MediaObjects filenames map to:
      https://static-content.springer.com/esm/{art|chp}%3A{encoded_doi}/MediaObjects/{rel}
    Absolute URLs are returned normalized with no alternate CDN URL.
    """
    href = str(raw_href or "").strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
        return "", ""
    href = normalize_bare_doi_url(href)
    if href.startswith(("http://", "https://")):
        return href, ""
    if href.startswith("//"):
        return f"https:{href}", ""
    if href.lower().startswith("10."):
        return f"https://doi.org/{href}", ""

    rel = href.lstrip("./").lstrip("/")
    rel = re.sub(r"^MediaObjects/", "", rel, flags=re.IGNORECASE)
    if not rel:
        return "", ""

    encoded_doi = urllib.parse.quote(doi, safe="")
    # Preserve subdirectory slashes inside rel if any, encode unsafe chars.
    rel_encoded = "/".join(urllib.parse.quote(seg, safe="._-~()") for seg in rel.split("/"))
    primary_prefix = "chp" if is_chapter else "art"
    alt_prefix = "art" if is_chapter else "chp"
    primary = f"https://static-content.springer.com/esm/{primary_prefix}%3A{encoded_doi}/MediaObjects/{rel_encoded}"
    alternate = f"https://static-content.springer.com/esm/{alt_prefix}%3A{encoded_doi}/MediaObjects/{rel_encoded}"
    return primary, alternate


def _is_html_document(text: str) -> bool:
    head = (text or "").lstrip()[:512].lower()
    return head.startswith("<!doctype html") or head.startswith("<html") or "<html" in head


def _xml_has_usable_fulltext(xml_text: str) -> bool:
    if not xml_text or _is_html_document(xml_text):
        return False
    lower = xml_text.lower()
    if "<body" in lower:
        return True
    if ("<article" in lower or "<book-part" in lower) and (
        "<supplementary-material" in lower or "<inline-supplementary-material" in lower
    ):
        return True
    return False


def _xml_matches_requested_doi(xml_text: str, requested_doi: str) -> bool:
    """Verify the XML record matches *requested_doi* if an explicit article/chapter DOI is present."""
    if not requested_doi:
        return True
    req_norm = _UNICODE_DASH_RE.sub("-", requested_doi).strip().lower()
    # Match <article-id pub-id-type="doi">... or <book-part-id book-part-id-type="doi">...
    matches = re.findall(
        r"<(?:article-id|book-part-id)\b[^>]*\b(?:pub-id-type|book-part-id-type)\s*=\s*['\"]doi['\"][^>]*>(.*?)</(?:article-id|book-part-id)>",
        xml_text,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if not matches:
        # Minimal or synthetic JATS snippets without <article-id> remain accepted.
        return True
    for raw in matches:
        clean = _UNICODE_DASH_RE.sub("-", re.sub(r"<[^>]+>", "", raw)).strip().lower()
        clean = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", clean)
        clean = re.sub(r"^doi:\s*", "", clean)
        if clean == req_norm:
            return True
    return False


def _query_springer_jats_endpoint(
    endpoint_url: str,
    doi: str,
    api_key: str,
    http: requests.Session,
    timeout: float,
) -> Tuple[Optional[str], str]:
    connect_tmo = max(1.0, min(10.0, float(timeout)))
    read_tmo = max(2.0, float(timeout))
    try:
        resp = http.get(
            endpoint_url,
            params={"q": f'doi:"{doi}"', "p": 1, "s": 1, "api_key": api_key},
            timeout=(connect_tmo, read_tmo),
        )
    except Exception as exc:
        return None, f"error:{type(exc).__name__}"

    status_code = getattr(resp, "status_code", 0)
    if status_code == 401:
        return None, "invalid_key"
    if status_code == 403:
        return None, "not_entitled"
    if status_code == 404:
        return None, "not_found"
    if status_code == 429:
        return None, "rate_limited"
    if status_code != 200:
        return None, f"error:http_{status_code}"

    xml_text = getattr(resp, "text", None) or ""
    if _is_html_document(xml_text):
        return None, "not_found"
    if _xml_has_usable_fulltext(xml_text):
        if not _xml_matches_requested_doi(xml_text, doi):
            return None, "not_found"
        return xml_text, "ok"
    return None, "not_entitled" if "<response" in xml_text.lower() else "not_found"


def fetch_springer_tdm_xml(
    doi: str,
    api_key: str,
    proxy: Optional[str] = None,
    timeout: float = 30.0,
    session: Optional[requests.Session] = None,
    allow_oa_fallback: bool = True,
) -> Tuple[Optional[str], str, str]:
    """Fetch JATS/BITS full-text XML for a Springer Nature DOI from the TDM API.

    Returns (xml_text | None, status, endpoint_name).
    status is one of:
      ok / no_key / not_springer / invalid_key / not_entitled /
      not_found / rate_limited / error:...
    """
    clean_key = str(api_key or "").strip()
    if not clean_key:
        return None, "no_key", ""

    clean_doi = extract_springer_nature_doi(doi)
    if not clean_doi:
        return None, "not_springer", ""

    owned_session = session is None
    http = session if session is not None else configure_session_direct(requests.Session(), proxy=proxy)
    if owned_session:
        http.headers.update({
            "User-Agent": _DEFAULT_USER_AGENT,
            "Accept": "application/xml, text/xml;q=0.9, */*;q=0.8",
        })

    try:
        xml, status = _query_springer_jats_endpoint(
            SPRINGER_TDM_URL, clean_doi, clean_key, http, timeout=timeout
        )
        if status == "ok" and xml:
            return xml, "ok", "xmldata/jats"

        # OA-only Basic keys may return 403 or empty <records/> on /xmldata/jats
        # while still serving OA articles (incl. all BMC) via /openaccess/jats.
        if allow_oa_fallback and status == "not_entitled":
            oa_xml, oa_status = _query_springer_jats_endpoint(
                SPRINGER_OA_JATS_URL, clean_doi, clean_key, http, timeout=timeout
            )
            if oa_status == "ok" and oa_xml:
                return oa_xml, "ok", "openaccess/jats"

        return None, status, "xmldata/jats"
    finally:
        if owned_session:
            try:
                http.close()
            except Exception:
                pass


def _is_repo_or_supp_external_url(url: str, own_doi: str, in_data_section: bool) -> bool:
    if not url:
        return False
    u = normalize_bare_doi_url(url.strip())
    if not u.startswith(("http://", "https://")):
        return False
    u_lower = u.lower()

    # Ignore self-DOI pointers (e.g. ESMHint "available at https://doi.org/10.1007/...")
    link_doi = extract_doi(u)
    if own_doi and link_doi and link_doi.lower() == own_doi.lower():
        if "static-content.springer.com/esm/" not in u_lower and "moesm" not in u_lower:
            return False

    # Always ignore obvious non-data links (licenses, ORCID, Crossref, publisher chrome)
    if any(
        noise in u_lower
        for noise in (
            "creativecommons.org/licenses/",
            "orcid.org",
            "crossref.org",
            "crossmark",
            "ror.org",
            "fundref",
            "springernature.com/gp/",
            "link.springer.com/journal/",
        )
    ):
        return False

    # Direct Springer ESM / MediaObjects URLs
    if "static-content.springer.com/esm/" in u_lower or (
        "springernature.com" in u_lower and _MOESM_TOKEN_RE.search(u_lower)
    ):
        return not is_article_figure_url(u)

    # Recognized scientific data repository DOIs / component supplement DOIs
    if REPO_OR_COMPONENT_DOI_PATTERN.search(u):
        return True

    host = (urllib.parse.urlparse(u).hostname or "").lower()
    if any(host == rh or host.endswith("." + rh) for rh in _REPO_HOSTS):
        return not is_excluded_url(u) and not is_article_figure_url(u)

    if in_data_section:
        if not is_excluded_url(u) and not is_article_figure_url(u):
            if check_data_extension(u) or _MOESM_TOKEN_RE.search(u_lower):
                return True
            if host in ("github.com", "gitlab.com") and len(urllib.parse.urlparse(u).path.strip("/").split("/")) >= 2:
                return True

    return False


def _parse_xml_root(xml_text: str) -> Optional[ET.Element]:
    if not xml_text:
        return None
    try:
        return ET.fromstring(xml_text)
    except ET.ParseError:
        pass
    # Fallback: strip malformed XML declarations/PIs or try lxml recovery -> ET
    try:
        from lxml import etree as _lxml_etree  # type: ignore

        parser = _lxml_etree.XMLParser(recover=True, resolve_entities=False)
        recovered = _lxml_etree.fromstring(xml_text.encode("utf-8", errors="ignore"), parser=parser)
        if recovered is not None:
            return ET.fromstring(_lxml_etree.tostring(recovered, encoding="unicode"))
    except Exception:
        pass
    return None


def _build_parent_map(root: ET.Element) -> Dict[ET.Element, ET.Element]:
    return {child: parent for parent in root.iter() for child in parent}


def _in_ancestor(elem: ET.Element, parent_map: Dict[ET.Element, ET.Element], names: Set[str]) -> bool:
    cur = elem
    while cur is not None:
        if _local_name(cur.tag) in names:
            return True
        cur = parent_map.get(cur)
    return False


def _nearest_section_title(elem: ET.Element, parent_map: Dict[ET.Element, ET.Element]) -> str:
    cur = elem
    while cur is not None:
        lname = _local_name(cur.tag)
        if lname in ("sec", "app", "notes", "supplementary-material", "fig"):
            for child in cur:
                if _local_name(child.tag) in ("title", "label"):
                    txt = _iter_clean_text(child)
                    if txt:
                        return txt
            notes_type = (cur.attrib or {}).get("notes-type") or (cur.attrib or {}).get("sec-type") or ""
            if notes_type:
                return str(notes_type)
        cur = parent_map.get(cur)
    return ""


def _extract_title_from_root(root: ET.Element) -> str:
    # Prefer <article-title>, then chapter <book-part-meta>/<title-group>/<title>, then <book-title>
    for target_tag in ("article-title", "chapter-title"):
        for elem in root.iter():
            if _local_name(elem.tag) == target_tag:
                txt = _iter_clean_text(elem)
                if txt:
                    return extract_article_title(f"<title>{_html.escape(txt)}</title>", default="") or sanitize_filename(txt)
    for elem in root.iter():
        if _local_name(elem.tag) == "book-part-meta":
            for sub in elem.iter():
                if _local_name(sub.tag) == "title":
                    txt = _iter_clean_text(sub)
                    if txt:
                        return extract_article_title(f"<title>{_html.escape(txt)}</title>", default="") or sanitize_filename(txt)
    for elem in root.iter():
        if _local_name(elem.tag) == "book-title":
            txt = _iter_clean_text(elem)
            if txt:
                return extract_article_title(f"<title>{_html.escape(txt)}</title>", default="") or sanitize_filename(txt)
    return ""


def _extract_declaration_text_from_root(root: ET.Element) -> Tuple[str, bool]:
    """Extract clean article text (excluding <ref-list> and chrome) and ESMHint flag."""
    chunks: List[str] = []
    has_esm_hint = False
    skip_tags = {"ref-list", "permissions", "license", "funding-group", "contrib-group", "aff", "query", "apiMessage".lower()}

    def _walk(node: ET.Element):
        nonlocal has_esm_hint
        lname = _local_name(node.tag)
        if lname in skip_tags:
            return
        if lname == "notes":
            nt = str((node.attrib or {}).get("notes-type") or "").lower()
            if "esm" in nt or "supp" in nt:
                has_esm_hint = True
        if node.text and node.text.strip():
            chunks.append(node.text.strip())
        for child in node:
            _walk(child)
            if child.tail and child.tail.strip():
                chunks.append(child.tail.strip())

    # Focus on actual record nodes (<article>, <book-part-wrapper>, <book-part>) if wrapped in <response>
    records = [el for el in root.iter() if _local_name(el.tag) in ("article", "book-part-wrapper", "book-part")]
    if records:
        # Walk top-most record(s) only (avoid walking <book-part> twice inside <book-part-wrapper>)
        top_records = []
        parent_map = _build_parent_map(root)
        for rec in records:
            if not _in_ancestor(parent_map.get(rec), parent_map, {"article", "book-part-wrapper", "book-part"}):
                top_records.append(rec)
        for rec in top_records:
            _walk(rec)
    else:
        _walk(root)

    text = re.sub(r"\s+", " ", " ".join(chunks)).strip()
    return text, has_esm_hint


def parse_springer_jats_xml(
    xml_text: str,
    doi: str,
    source_url: str = "",
) -> SpringerTDMResult:
    """Parse Springer Nature JATS / BITS XML into supplementary candidates and evidence."""
    clean_doi = extract_springer_nature_doi(doi) or (extract_doi(doi) or doi or "").strip()
    root = _parse_xml_root(xml_text)

    if root is None:
        return SpringerTDMResult(
            doi=clean_doi,
            status="error:xml_parse",
            xml_text=xml_text or "",
            detail="Failed to parse JATS XML response",
        )

    all_tags = {_local_name(el.tag) for el in root.iter()}
    is_chapter = bool(
        {"book-part", "book-part-wrapper", "book-chapter", "chapter-title"} & all_tags
        or "/chapter/" in (source_url or "").lower()
        or bool(_CHAPTER_DOI_RE.match(clean_doi))
    )
    canonical_url = (
        f"https://link.springer.com/chapter/{clean_doi}"
        if is_chapter
        else f"https://link.springer.com/article/{clean_doi}"
    )

    title = _extract_title_from_root(root)
    declaration_text, has_esm_hint = _extract_declaration_text_from_root(root)
    parent_map = _build_parent_map(root)

    # Collect <xref ref-type="supplementary-material" rid="..."> texts so MOESM files
    # inherit explicit table labels referenced in the body (e.g. "Supplementary Table S1").
    xref_texts_by_rid: Dict[str, List[str]] = {}
    for el in root.iter():
        if _local_name(el.tag) != "xref":
            continue
        if _in_ancestor(el, parent_map, {"ref-list"}):
            continue
        rid = str((el.attrib or {}).get("rid") or "").strip()
        ref_type = str((el.attrib or {}).get("ref-type") or "").strip().lower()
        if not rid:
            continue
        if ref_type in ("supplementary-material", "media", "app") or rid.lower().startswith("moesm"):
            xtxt = _iter_clean_text(el)
            if xtxt:
                xref_texts_by_rid.setdefault(rid, []).append(xtxt)

    candidates: List[Candidate] = []
    seen_urls: Set[str] = set()
    visited_media: Set[int] = set()
    visited_ext_links: Set[int] = set()
    unresolved_supp_elements = 0

    def _add_candidate(
        url: str,
        alt_cdn_url: str = "",
        raw_href: str = "",
        label: str = "",
        caption: str = "",
        el_id: str = "",
        mimetype: str = "",
        mime_subtype: str = "",
        section: str = "springer_tdm_supplement",
        match_rule: str = "springer_tdm_jats_xml",
    ) -> bool:
        if not url:
            return False
        norm = _normalize_url_for_dedup(url.split("#")[0].strip())
        if not norm or norm in seen_urls:
            return False
        seen_urls.add(norm)

        fname = extract_filename_from_url(url)
        if not fname or fname == "downloaded_file" or "." not in fname:
            # Prefer raw relative filename if available
            rel_base = os.path.basename(raw_href.split("?", 1)[0].split("#", 1)[0]) if raw_href else ""
            if rel_base and "." in rel_base:
                fname = sanitize_filename(rel_base)
            else:
                ext = _infer_ext_from_mime(mimetype, mime_subtype)
                stem = sanitize_filename(rel_base or el_id or label or "supplement")
                if ext and not stem.lower().endswith(ext):
                    fname = f"{stem}{ext}"
                else:
                    fname = stem
        else:
            fname = sanitize_filename(fname)

        link_parts = [p for p in (label, caption) if p]
        link_text = " — ".join(link_parts) if link_parts else (el_id or fname)
        if len(link_text) > 260:
            link_text = link_text[:257].rstrip() + "..."

        xref_joined = " ".join(xref_texts_by_rid.get(el_id, ())) if el_id else ""
        id_source = " ".join(p for p in (label, caption, fname, el_id, xref_joined) if p)
        table_ids = supplementary_table_ids(id_source, in_supplementary_context=True)

        extra: Dict[str, Any] = {
            "structural_supp": True,
            "springer_tdm": True,
        }
        if el_id:
            extra["moesm_id"] = el_id
        if alt_cdn_url:
            extra["alt_cdn_url"] = alt_cdn_url
        if mimetype or mime_subtype:
            extra["mimetype"] = f"{mimetype}/{mime_subtype}".strip("/")

        candidates.append(
            Candidate(
                url=url,
                filename=fname,
                link_text=link_text,
                section=section,
                match_rule=match_rule,
                source_tag="api",
                source_url=canonical_url,
                extra_info=extra,
                covered_table_ids=table_ids,
            )
        )
        return True

    # Pass 1: Explicit <supplementary-material> and <inline-supplementary-material> elements
    for el in root.iter():
        lname = _local_name(el.tag)
        if lname not in ("supplementary-material", "inline-supplementary-material"):
            continue
        if _in_ancestor(el, parent_map, {"ref-list"}):
            continue

        el_id = str((el.attrib or {}).get("id") or "").strip()
        label = ""
        caption = ""
        for child in el:
            cl = _local_name(child.tag)
            if cl == "label" and not label:
                label = _iter_clean_text(child)
            elif cl == "caption" and not caption:
                caption = _iter_clean_text(child)

        yielded_any = False

        # Direct href on <supplementary-material> itself
        self_href = _get_href_attr(el)
        if self_href:
            u, alt_u = build_springer_esm_cdn_url(clean_doi, self_href, is_chapter=is_chapter)
            if u and not _is_self_article_doi_url(u, clean_doi):
                if _add_candidate(
                    u,
                    alt_cdn_url=alt_u,
                    raw_href=self_href,
                    label=label,
                    caption=caption,
                    el_id=el_id,
                    mimetype=str((el.attrib or {}).get("mimetype") or ""),
                    mime_subtype=str((el.attrib or {}).get("mime-subtype") or ""),
                ):
                    yielded_any = True

        # Nested <media>, <ext-link>, <uri>, and ESM <graphic> elements
        for sub in el.iter():
            if sub is el:
                continue
            sl = _local_name(sub.tag)
            if sl == "media":
                visited_media.add(id(sub))
                href = _get_href_attr(sub)
                if not href:
                    continue
                sub_caption = caption
                for mc in sub:
                    if _local_name(mc.tag) == "caption":
                        mc_txt = _iter_clean_text(mc)
                        if mc_txt:
                            sub_caption = mc_txt
                            break
                sub_label = label
                if not sub_label:
                    for mc in sub:
                        if _local_name(mc.tag) == "label":
                            sub_label = _iter_clean_text(mc)
                            break
                u, alt_u = build_springer_esm_cdn_url(clean_doi, href, is_chapter=is_chapter)
                if u:
                    if _add_candidate(
                        u,
                        alt_cdn_url=alt_u,
                        raw_href=href,
                        label=sub_label,
                        caption=sub_caption,
                        el_id=el_id or str((sub.attrib or {}).get("id") or "").strip(),
                        mimetype=str((sub.attrib or {}).get("mimetype") or ""),
                        mime_subtype=str((sub.attrib or {}).get("mime-subtype") or ""),
                    ):
                        yielded_any = True
            elif sl in ("ext-link", "uri"):
                visited_ext_links.add(id(sub))
                href = _get_href_attr(sub) or _iter_clean_text(sub)
                if not href:
                    continue
                u, alt_u = build_springer_esm_cdn_url(clean_doi, href, is_chapter=is_chapter)
                if u and not _is_self_article_doi_url(u, clean_doi) and not is_excluded_url(u):
                    if _add_candidate(
                        u,
                        alt_cdn_url=alt_u,
                        raw_href=href,
                        label=label or _iter_clean_text(sub),
                        caption=caption,
                        el_id=el_id,
                        match_rule="springer_tdm_supp_ext_link",
                    ):
                        yielded_any = True
            elif sl == "graphic":
                href = _get_href_attr(sub)
                if href and _MOESM_TOKEN_RE.search(href) and not is_article_figure_url(href):
                    u, alt_u = build_springer_esm_cdn_url(clean_doi, href, is_chapter=is_chapter)
                    if u:
                        if _add_candidate(
                            u,
                            alt_cdn_url=alt_u,
                            raw_href=href,
                            label=label,
                            caption=caption,
                            el_id=el_id,
                        ):
                            yielded_any = True

        if not yielded_any:
            unresolved_supp_elements += 1

    # Pass 2: Standalone <media> elements outside <supplementary-material>
    for el in root.iter():
        if _local_name(el.tag) != "media" or id(el) in visited_media:
            continue
        if _in_ancestor(el, parent_map, {"ref-list"}):
            continue
        href = _get_href_attr(el)
        if not href:
            continue
        el_id = str((el.attrib or {}).get("id") or "").strip()
        mimetype = str((el.attrib or {}).get("mimetype") or "")
        mime_subtype = str((el.attrib or {}).get("mime-subtype") or "")

        label = ""
        caption = ""
        for ch in el:
            cl = _local_name(ch.tag)
            if cl == "label" and not label:
                label = _iter_clean_text(ch)
            elif cl == "caption" and not caption:
                caption = _iter_clean_text(ch)

        parent = parent_map.get(el)
        if parent is not None and _local_name(parent.tag) in ("fig", "table-wrap", "sec", "app"):
            if not label:
                for ch in parent:
                    if _local_name(ch.tag) == "label":
                        label = _iter_clean_text(ch)
                        break
            if not caption:
                for ch in parent:
                    if _local_name(ch.tag) == "caption":
                        caption = _iter_clean_text(ch)
                        break

        context_str = f"{el_id} {label} {caption}"
        is_supp_media = (
            bool(_MOESM_TOKEN_RE.search(href))
            or bool(check_data_extension(href))
            or bool(SUPP_KEYWORD_PATTERN.search(href))
            or bool(is_explicit_supp_table(context_str))
            or bool(SUPP_KEYWORD_PATTERN.search(context_str))
        )
        if not is_supp_media or is_article_figure_url(href):
            continue

        u, alt_u = build_springer_esm_cdn_url(clean_doi, href, is_chapter=is_chapter)
        if u:
            _add_candidate(
                u,
                alt_cdn_url=alt_u,
                raw_href=href,
                label=label,
                caption=caption,
                el_id=el_id,
                mimetype=mimetype,
                mime_subtype=mime_subtype,
                match_rule="springer_tdm_media",
            )

    # Pass 3: External repository / direct supplement <ext-link> and <uri> elements
    for el in root.iter():
        if _local_name(el.tag) not in ("ext-link", "uri") or id(el) in visited_ext_links:
            continue
        if _in_ancestor(el, parent_map, {"ref-list", "permissions", "license", "contrib-group", "funding-group"}):
            continue
        href = _get_href_attr(el) or _iter_clean_text(el)
        if not href:
            continue
        if href.lower().startswith("10."):
            href = f"https://doi.org/{href}"
        sec_title = _nearest_section_title(el, parent_map)
        in_data_section = bool(_DATA_SECTION_TITLE_RE.search(sec_title))
        if not _is_repo_or_supp_external_url(href, clean_doi, in_data_section=in_data_section):
            continue
        url_norm = normalize_bare_doi_url(href)
        sec_name = "data_availability" if "availability" in sec_title.lower() else "springer_tdm_repository"
        _add_candidate(
            url_norm,
            raw_href=href,
            label=_iter_clean_text(el) or sec_title,
            caption=sec_title if sec_title and sec_title != _iter_clean_text(el) else "",
            section=sec_name,
            match_rule="springer_tdm_ext_link",
        )

    # Check whether the full-text XML mentions any supplementary material / ESM
    mentions_supplements = bool(
        has_esm_hint
        or unresolved_supp_elements > 0
        or supplementary_table_ids(declaration_text)
        or declared_file_count(declaration_text)
        or _SUPP_MENTION_RE.search(declaration_text)
    )

    synthetic_html = (
        f"<html><head><title>{_html.escape(title or clean_doi)}</title></head>"
        f"<body><article>{_html.escape(declaration_text)}</article></body></html>"
    )

    return SpringerTDMResult(
        doi=clean_doi,
        status="ok",
        title=title,
        is_chapter=is_chapter,
        canonical_url=canonical_url,
        xml_text=xml_text,
        declaration_text=declaration_text,
        synthetic_html=synthetic_html,
        candidates=candidates,
        unresolved_supp_elements=unresolved_supp_elements,
        mentions_supplements=mentions_supplements,
    )


def _is_self_article_doi_url(url: str, own_doi: str) -> bool:
    if not url or not own_doi:
        return False
    u_lower = url.lower()
    if "static-content.springer.com/esm/" in u_lower or _MOESM_TOKEN_RE.search(u_lower):
        return False
    link_doi = extract_doi(url)
    return bool(link_doi and link_doi.lower() == own_doi.lower())


def discover_springer_tdm(
    doi_or_url: str,
    api_key: str,
    proxy: Optional[str] = None,
    timeout: float = 30.0,
    session: Optional[requests.Session] = None,
    source_url: str = "",
    allow_oa_fallback: bool = True,
) -> SpringerTDMResult:
    """High-level entry point: fetch Springer TDM JATS XML and extract supplement candidates."""
    t0 = time.monotonic()
    clean_doi = extract_springer_nature_doi(doi_or_url)
    if not clean_doi:
        return SpringerTDMResult(
            status="not_springer",
            elapsed_seconds=time.monotonic() - t0,
        )
    clean_key = str(api_key or "").strip()
    if not clean_key:
        return SpringerTDMResult(
            doi=clean_doi,
            status="no_key",
            elapsed_seconds=time.monotonic() - t0,
        )

    xml_text, status, endpoint = fetch_springer_tdm_xml(
        clean_doi,
        clean_key,
        proxy=proxy,
        timeout=timeout,
        session=session,
        allow_oa_fallback=allow_oa_fallback,
    )
    if status != "ok" or not xml_text:
        return SpringerTDMResult(
            doi=clean_doi,
            status=status,
            endpoint=endpoint,
            elapsed_seconds=time.monotonic() - t0,
            detail=_redact_secret(format_springer_tdm_status_message(status), clean_key),
        )

    res = parse_springer_jats_xml(xml_text, clean_doi, source_url=source_url or doi_or_url)
    res.endpoint = endpoint
    res.elapsed_seconds = time.monotonic() - t0
    return res


def validate_springer_tdm_key(
    api_key: str,
    proxy: Optional[str] = None,
    timeout: float = 20.0,
    session: Optional[requests.Session] = None,
) -> Dict[str, str]:
    """Probe a Springer TDM API key against a known paywalled 10.1007 article.

    Mirrors scansci-pdf's validate_springer_key() semantics:
      - no_key       : springer_api_key is empty
      - entitled     : institutional TDM subscription full text available
      - invalid_key  : HTTP 401 (bad or inactive API key)
      - not_entitled : valid key without institutional TDM rights (OA-only)
      - rate_limited : HTTP 429
      - error:...    : transport or unexpected HTTP error
    """
    clean_key = str(api_key or "").strip()
    if not clean_key:
        return {"status": "no_key", "detail": "springer_api_key / SPRINGER_API_KEY is empty"}

    _xml, status, _ep = fetch_springer_tdm_xml(
        SPRINGER_ENTITLEMENT_PROBE_DOI,
        clean_key,
        proxy=proxy,
        timeout=timeout,
        session=session,
        allow_oa_fallback=False,
    )
    if status == "ok":
        return {
            "status": "entitled",
            "detail": (
                "Institutional Springer TDM full text available "
                f"(probe DOI {SPRINGER_ENTITLEMENT_PROBE_DOI} returned JATS body)."
            ),
        }
    if status == "invalid_key":
        return {
            "status": "invalid_key",
            "detail": "API rejected the key (HTTP 401). Recreate key at https://dev.springernature.com/.",
        }
    if status == "not_entitled":
        return {
            "status": "not_entitled",
            "detail": (
                "Key accepted, but no full text returned for the paywalled probe article — "
                "account needs an institutional Springer subscription with TDM rights "
                "(affiliated via institutional email / ORCID); OA-only keys still work for OA papers (incl. all BMC)."
            ),
        }
    if status == "rate_limited":
        return {
            "status": "rate_limited",
            "detail": "Springer Nature API rate limit exceeded (HTTP 429); retry later.",
        }
    return {
        "status": status,
        "detail": _redact_secret(f"Probe returned status={status}", clean_key),
    }


def format_springer_tdm_status_message(result_or_status: Any) -> str:
    """Return a concise diagnostic message for non-ok Springer TDM statuses."""
    status = getattr(result_or_status, "status", result_or_status)
    if status == "invalid_key":
        return (
            "HTTP 401 — Springer TDM API key rejected. "
            "Verify SPRINGER_API_KEY / springer_api_key at https://dev.springernature.com/."
        )
    if status == "not_entitled":
        return (
            "Key accepted but no TDM full-text entitlement for this 10.1007 paper "
            "(institutional Springer TDM rights required for paywalled articles); "
            "falling back to standard pipeline."
        )
    if status == "rate_limited":
        return "HTTP 429 — Springer Nature API rate limit reached; falling back to standard pipeline."
    if status == "not_found":
        return "Article not available in Springer TDM JATS index; falling back to standard pipeline."
    if status == "no_key":
        return "SPRINGER_API_KEY not configured."
    return f"Springer TDM API unavailable ({status}); falling back to standard pipeline."


def _main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Springer Nature Full Text API (TDM) key check and Springer Nature supplement discovery"
    )
    parser.add_argument("target", nargs="?", help="Optional Springer Nature DOI (10.1007/10.1186/10.1038/...) or SpringerLink URL to inspect")
    parser.add_argument(
        "--check", action="store_true",
        help="Probe SPRINGER_API_KEY institutional TDM entitlement against a known paywalled 10.1007 DOI",
    )
    parser.add_argument("--proxy", default=None, help="Explicit proxy URL (default: direct connection)")
    parser.add_argument("--json", action="store_true", help="Output structured JSON")
    args = parser.parse_args(argv)

    cfg = load_local_skill_config()
    api_key = str(os.environ.get("SPRINGER_API_KEY") or cfg.get("springer_api_key") or "").strip()
    proxy = args.proxy or os.environ.get("SCANSCI_PDF_PROXY", "").strip() or str(cfg.get("network_proxy") or "").strip() or None

    if args.check or not args.target:
        verdict = validate_springer_tdm_key(api_key, proxy=proxy)
        if args.json:
            print(json.dumps(verdict, ensure_ascii=False, indent=2))
        else:
            print(f"Springer TDM status: {verdict['status']}")
            print(f"Detail: {verdict['detail']}")
        return 0 if verdict["status"] in ("entitled", "not_entitled") else 1

    res = discover_springer_tdm(args.target, api_key=api_key, proxy=proxy)
    if args.json:
        payload = {
            "doi": res.doi,
            "status": res.status,
            "endpoint": res.endpoint,
            "title": res.title,
            "is_chapter": res.is_chapter,
            "canonical_url": res.canonical_url,
            "mentions_supplements": res.mentions_supplements,
            "unresolved_supp_elements": res.unresolved_supp_elements,
            "elapsed_seconds": round(res.elapsed_seconds, 3),
            "detail": res.detail,
            "candidates": [c.to_dict() for c in res.candidates],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"DOI:        {res.doi or args.target}")
        print(f"Status:     {res.status} ({res.endpoint or 'n/a'}, {res.elapsed_seconds:.2f}s)")
        if res.title:
            print(f"Title:      {res.title}")
        if res.detail:
            print(f"Detail:     {res.detail}")
        print(f"Candidates: {len(res.candidates)}")
        for idx, cand in enumerate(res.candidates, 1):
            print(f"  [{idx}] {cand.filename} -> {cand.url}")
            if cand.link_text:
                print(f"      Text: {cand.link_text}")
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(_main())
