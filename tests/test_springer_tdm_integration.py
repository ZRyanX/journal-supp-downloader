"""Tests for Springer Nature Full Text API (TDM) fast channel (10.1007/BMC/Nature prefixes).

Covers:
  - DOI extraction & normalization (10.1007 articles, chapters, suffixes, unicode dashes)
  - JATS/BITS XML fetching, status classification (ok/invalid_key/not_entitled/rate_limited/not_found),
    OA JATS fallback on 403/empty, HTML rejection, wrong-DOI guard, secret redaction, direct/proxy routing
  - JATS/BITS XML parsing (<supplementary-material>, <media>, MOESM CDN URL construction for art/chp,
    <xref> table ID propagation, external repo <ext-link>, <ref-list> exclusion, unresolved tags,
    ESMHint & Online Resource mention detection)
  - Key validation (validate_springer_tdm_key) & local config/.env/scansci-pdf precedence
  - End-to-end integration in scansci_supp_downloader.py and journal_downloader.py
    (browser-free complete fast path, --list-only, alt_cdn_url fallback, partial-download recovery,
    partial-discovery merge, confirmed zero-supplement skip, zero-with-mentions fallback, --no-api)
"""

import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.dirname(__file__))

from archive_fixture import office_archive  # noqa: E402
import browserskill_adapter as bsk  # noqa: E402
import journal_downloader as jd  # noqa: E402
import scansci_supp_downloader as ssd  # noqa: E402
import springer_tdm as stdm  # noqa: E402
import supp_finder as sf  # noqa: E402


REAL_STYLE_ARTICLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<response>
  <apiMessage>This XML was provided by Springer Nature</apiMessage>
  <records>
    <article xmlns:xlink="http://www.w3.org/1999/xlink" dtd-version="1.2">
      <front>
        <article-meta>
          <article-id pub-id-type="doi">10.1007/s00126-026-01457-0</article-id>
          <title-group>
            <article-title>Genetic model for <italic>fluorite</italic> mineralization at the AGS deposit</article-title>
          </title-group>
          <permissions>
            <license>
              <ext-link ext-link-type="uri" xlink:href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</ext-link>
            </license>
          </permissions>
        </article-meta>
      </front>
      <body>
        <sec id="Sec1">
          <title>Results</title>
          <p>Analytical trace-element compositions are given in
            <xref ref-type="supplementary-material" rid="MOESM2">Supplementary Table S1</xref>
            and petrographic notes in <xref ref-type="supplementary-material" rid="MOESM1">ESM 1</xref>.
          </p>
          <fig id="Fig1">
            <label>Fig. 1</label>
            <graphic xlink:href="MediaObjects/126_2026_1457_Fig1_HTML.png"/>
          </fig>
        </sec>
      </body>
      <back>
        <notes notes-type="ESMHint">
          <p>The online version contains supplementary material available at
            <ext-link ext-link-type="doi" xlink:href="10.1007/s00126-026-01457-0">10.1007/s00126-026-01457-0</ext-link>.
          </p>
        </notes>
        <app-group>
          <app id="App1">
            <title>Supplementary Information</title>
            <supplementary-material id="MOESM1" position="float">
              <media xlink:href="126_2026_1457_MOESM1_ESM.docx" mimetype="application"
                     mime-subtype="vnd.openxmlformats-officedocument.wordprocessingml.document">
                <caption><p>Supplementary Material 1 (DOCX 31.3 KB)</p></caption>
              </media>
            </supplementary-material>
            <supplementary-material id="MOESM2" position="float">
              <media xlink:href="MediaObjects/126_2026_1457_MOESM2_ESM.xlsx" mimetype="application"
                     mime-subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet">
                <caption><p>Supplementary Material 2 (XLSX 70.9 KB)</p></caption>
              </media>
            </supplementary-material>
          </app>
        </app-group>
        <ref-list>
          <ref id="CR1">
            <mixed-citation>Other paper with Supplementary Table S9 and
              <ext-link xlink:href="https://zenodo.org/records/999999">unrelated dataset</ext-link>.
            </mixed-citation>
          </ref>
        </ref-list>
      </back>
    </article>
  </records>
</response>
"""

CHAPTER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<response>
  <records>
    <book-part-wrapper xmlns:xlink="http://www.w3.org/1999/xlink">
      <book-part>
        <book-part-meta>
          <book-part-id book-part-id-type="doi">10.1007/978-3-031-12345-6_4</book-part-id>
          <title-group><title>Geochemical Workflows in Ore Systems</title></title-group>
        </book-part-meta>
        <body><p>See attached dataset.</p></body>
        <back>
          <supplementary-material id="MOESM1">
            <label>Electronic supplementary material 1</label>
            <media xlink:href="978-3-031-12345-6_4_MOESM1_ESM.xlsx" mimetype="application" mime-subtype="xlsx"/>
          </supplementary-material>
        </back>
      </book-part>
    </book-part-wrapper>
  </records>
</response>
"""

ZERO_SUPP_CLEAN_XML = """<?xml version="1.0" encoding="UTF-8"?>
<response>
  <records>
    <article xmlns:xlink="http://www.w3.org/1999/xlink">
      <front>
        <article-meta>
          <article-id pub-id-type="doi">10.1007/s00208-025-03286-4</article-id>
          <title-group><article-title>Pure Algebraic Geometry Theorem</article-title></title-group>
        </article-meta>
      </front>
      <body>
        <p>Proof of Theorem 1 and Proposition 2 with all derivations shown inline.</p>
      </body>
      <back>
        <ref-list>
          <ref id="CR1"><mixed-citation>Cited paper with Table S1.</mixed-citation></ref>
        </ref-list>
      </back>
    </article>
  </records>
</response>
"""

ZERO_SUPP_WITH_MENTION_XML = """<?xml version="1.0" encoding="UTF-8"?>
<response>
  <records>
    <article xmlns:xlink="http://www.w3.org/1999/xlink">
      <front>
        <article-meta>
          <article-id pub-id-type="doi">10.1007/s00126-024-09999-1</article-id>
          <title-group><article-title>Paper Mentioning Online Resource</article-title></title-group>
        </article-meta>
      </front>
      <body>
        <p>Detailed microprobe data are presented in Online Resource 1.</p>
      </body>
      <back>
        <notes notes-type="ESMHint"><p>The online version contains supplementary material.</p></notes>
      </back>
    </article>
  </records>
</response>
"""


class TestSpringerDoiAndCdn(unittest.TestCase):
    def test_extract_springer_nature_doi_variants(self):
        cases = [
            ("10.1007/s00126-026-01457-0", "10.1007/s00126-026-01457-0"),
            ("doi:10.1007/s00126-026-01457-0", "10.1007/s00126-026-01457-0"),
            ("https://doi.org/10.1007/s00126-026-01457-0", "10.1007/s00126-026-01457-0"),
            ("https://link.springer.com/article/10.1007%2Fs00126-026-01457-0#Sec3", "10.1007/s00126-026-01457-0"),
            ("https://link.springer.com/chapter/10.1007/978-3-031-12345-6_4", "10.1007/978-3-031-12345-6_4"),
            ("https://link.springer.com/content/pdf/10.1007/s00126-026-01457-0.pdf", "10.1007/s00126-026-01457-0"),
            ("https://link.springer.com/article/10.1007/s00126-026-01457-0/tables/1", "10.1007/s00126-026-01457-0"),
            ("10.1007/s00126\u2013026\u201401457\u22120", "10.1007/s00126-026-01457-0"),
            # BMC (10.1186) and Nature (10.1038) prefixes aligned with zte:
            # OA content reachable via TDM API + CDN without a browser.
            ("10.1186/s12864-024-12345-6", "10.1186/s12864-024-12345-6"),
            ("https://bmcbioinformatics.biomedcentral.com/articles/10.1186/s12864-024-12345-6", "10.1186/s12864-024-12345-6"),
            ("10.1038/s41586-024-08328-6", "10.1038/s41586-024-08328-6"),
            ("10.3758/s13423-024-00001-1", "10.3758/s13423-024-00001-1"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(stdm.extract_springer_nature_doi(raw), expected)
                # Backwards-compatible alias resolves identically.
                self.assertEqual(stdm.extract_springer_1007_doi(raw), expected)

        for non_springer in (
            "",
            "10.1016/j.oregeorev.2026.107349",
            # Slug URL carries no DOI to query the API with.
            "https://www.nature.com/articles/s41586-024-08328-6",
            "10.1007/",
            "10.1186/",
        ):
            self.assertIsNone(stdm.extract_springer_nature_doi(non_springer))

    def test_build_springer_esm_cdn_url(self):
        primary, alt = stdm.build_springer_esm_cdn_url(
            "10.1007/s00126-026-01457-0",
            "MediaObjects/126_2026_1457_MOESM1_ESM.docx",
            is_chapter=False,
        )
        self.assertEqual(
            primary,
            "https://static-content.springer.com/esm/art%3A10.1007%2Fs00126-026-01457-0/MediaObjects/126_2026_1457_MOESM1_ESM.docx",
        )
        self.assertEqual(
            alt,
            "https://static-content.springer.com/esm/chp%3A10.1007%2Fs00126-026-01457-0/MediaObjects/126_2026_1457_MOESM1_ESM.docx",
        )

        chp_primary, chp_alt = stdm.build_springer_esm_cdn_url(
            "10.1007/978-3-031-12345-6_4",
            "978-3-031-12345-6_4_MOESM1_ESM.xlsx",
            is_chapter=True,
        )
        self.assertIn("/esm/chp%3A10.1007%2F978-3-031-12345-6_4/MediaObjects/", chp_primary)
        self.assertIn("/esm/art%3A10.1007%2F978-3-031-12345-6_4/MediaObjects/", chp_alt)

        abs_url, abs_alt = stdm.build_springer_esm_cdn_url(
            "10.1007/s00126-026-01457-0",
            "https://static-content.springer.com/esm/art%3A10.1007%2Fs00126-026-01457-0/MediaObjects/file.zip",
        )
        self.assertTrue(abs_url.endswith("/file.zip"))
        self.assertEqual(abs_alt, "")

        # Fragment-only href must be ignored
        self.assertEqual(stdm.build_springer_esm_cdn_url("10.1007/s00126-026-01457-0", "#MOESM1"), ("", ""))


class TestSpringerJatsFetchAndParse(unittest.TestCase):
    def test_parse_real_style_article_xml(self):
        res = stdm.parse_springer_jats_xml(REAL_STYLE_ARTICLE_XML, "10.1007/s00126-026-01457-0")
        self.assertTrue(res.ok)
        self.assertFalse(res.is_chapter)
        self.assertEqual(res.canonical_url, "https://link.springer.com/article/10.1007/s00126-026-01457-0")
        self.assertEqual(res.title, "Genetic model for fluorite mineralization at the AGS deposit")
        self.assertEqual(res.unresolved_supp_elements, 0)
        self.assertTrue(res.mentions_supplements)

        urls = [c.url for c in res.candidates]
        self.assertEqual(
            urls,
            [
                "https://static-content.springer.com/esm/art%3A10.1007%2Fs00126-026-01457-0/MediaObjects/126_2026_1457_MOESM1_ESM.docx",
                "https://static-content.springer.com/esm/art%3A10.1007%2Fs00126-026-01457-0/MediaObjects/126_2026_1457_MOESM2_ESM.xlsx",
            ],
        )
        # Body <xref rid="MOESM2">Supplementary Table S1</xref> must map S1 to MOESM2!
        self.assertIn("S1", res.candidates[1].covered_table_ids)
        # <ref-list> citations ("Table S9", unrelated Zenodo) and Fig1_HTML.png and CC license must be excluded!
        self.assertNotIn("S9", res.declaration_text)
        self.assertFalse(any("zenodo" in u for u in urls))
        self.assertFalse(any("Fig1" in u for u in urls))
        self.assertFalse(any("creativecommons" in u for u in urls))

    def test_parse_chapter_xml(self):
        res = stdm.parse_springer_jats_xml(CHAPTER_XML, "10.1007/978-3-031-12345-6_4")
        self.assertTrue(res.ok)
        self.assertTrue(res.is_chapter)
        self.assertEqual(res.canonical_url, "https://link.springer.com/chapter/10.1007/978-3-031-12345-6_4")
        self.assertEqual(res.title, "Geochemical Workflows in Ore Systems")
        self.assertEqual(len(res.candidates), 1)
        self.assertIn("/esm/chp%3A10.1007%2F978-3-031-12345-6_4/MediaObjects/978-3-031-12345-6_4_MOESM1_ESM.xlsx", res.candidates[0].url)
        self.assertIn("/esm/art%3A", res.candidates[0].extra_info.get("alt_cdn_url", ""))

    def test_parse_bmc_article_xml_and_discover_gate(self):
        # BMC (10.1186) is all-OA: TDM JATS + MOESM CDN must work without
        # the browser route that hits Cloudflare Turnstile interstitials.
        bmc_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <response><records>
          <article xmlns:xlink="http://www.w3.org/1999/xlink">
            <front><article-meta>
              <article-id pub-id-type="doi">10.1186/s12864-024-12345-6</article-id>
              <title-group><article-title>BMC Genomics Supplementary Study</article-title></title-group>
            </article-meta></front>
            <body>
              <p>Counts are given in
                <xref ref-type="supplementary-material" rid="MOESM1">Additional file 1: Table S1</xref>.
              </p>
            </body>
            <back>
              <supplementary-material id="MOESM1">
                <label>Additional file 1</label>
                <media xlink:href="12864_2024_12345_MOESM1_ESM.xlsx" mimetype="application"
                       mime-subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet">
                  <caption><p>Table S1. Gene counts (XLSX 42 KB)</p></caption>
                </media>
              </supplementary-material>
            </back>
          </article>
        </records></response>"""
        res = stdm.parse_springer_jats_xml(bmc_xml, "10.1186/s12864-024-12345-6")
        self.assertTrue(res.ok)
        self.assertFalse(res.is_chapter)
        self.assertEqual(
            [c.url for c in res.candidates],
            ["https://static-content.springer.com/esm/art%3A10.1186%2Fs12864-024-12345-6/MediaObjects/12864_2024_12345_MOESM1_ESM.xlsx"],
        )
        self.assertIn("/esm/chp%3A", res.candidates[0].extra_info.get("alt_cdn_url", ""))

        # Discover gate: BMC DOI reaches the fetch layer (mocked), a
        # non-Springer DOI is rejected before any fetch.
        with patch.object(stdm, "fetch_springer_tdm_xml", return_value=(bmc_xml, "ok", "xmldata/jats")) as mock_fetch:
            got = stdm.discover_springer_tdm("10.1186/s12864-024-12345-6", "dummy-key")
            self.assertTrue(got.ok)
            self.assertEqual(len(got.candidates), 1)
            mock_fetch.assert_called_once()
        with patch.object(stdm, "fetch_springer_tdm_xml") as mock_fetch:
            got = stdm.discover_springer_tdm("10.1016/j.oregeorev.2026.107349", "dummy-key")
            self.assertEqual(got.status, "not_springer")
            mock_fetch.assert_not_called()

    def test_parse_external_repo_and_standalone_media_and_unresolved_tag(self):
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <response><records>
          <article xmlns:xlink="http://www.w3.org/1999/xlink">
            <front><article-meta>
              <article-id pub-id-type="doi">10.1007/s00126-025-00001-x</article-id>
              <title-group><article-title>Repo and Media Paper</article-title></title-group>
            </article-meta></front>
            <body>
              <fig id="Fig2">
                <label>Additional file 1</label>
                <media xlink:href="126_2025_1_MOESM1_ESM.mp4" mimetype="video" mime-subtype="mp4"/>
              </fig>
              <sec><title>Data availability</title>
                <p>Datasets archived at
                  <ext-link ext-link-type="uri" xlink:href="https://doi.org/10.5281/zenodo.7777777">Zenodo</ext-link>
                  and <ext-link ext-link-type="uri" xlink:href="https://figshare.com/articles/dataset/Ore_data/123456">Figshare</ext-link>.
                </p>
              </sec>
            </body>
            <back>
              <supplementary-material id="MOESM2">
                <label>Supplementary Table S2</label>
              </supplementary-material>
            </back>
          </article>
        </records></response>"""
        res = stdm.parse_springer_jats_xml(xml, "10.1007/s00126-025-00001-x")
        self.assertTrue(res.ok)
        self.assertEqual(res.unresolved_supp_elements, 1)
        urls = [c.url for c in res.candidates]
        self.assertTrue(any("126_2025_1_MOESM1_ESM.mp4" in u for u in urls))
        self.assertIn("https://doi.org/10.5281/zenodo.7777777", urls)
        self.assertIn("https://figshare.com/articles/dataset/Ore_data/123456", urls)

    def test_parse_zero_supplements_clean_vs_mentions(self):
        clean = stdm.parse_springer_jats_xml(ZERO_SUPP_CLEAN_XML, "10.1007/s00208-025-03286-4")
        self.assertTrue(clean.ok)
        self.assertEqual(clean.candidates, [])
        self.assertFalse(clean.mentions_supplements)
        self.assertEqual(clean.unresolved_supp_elements, 0)

        mentioned = stdm.parse_springer_jats_xml(ZERO_SUPP_WITH_MENTION_XML, "10.1007/s00126-024-09999-1")
        self.assertTrue(mentioned.ok)
        self.assertEqual(mentioned.candidates, [])
        self.assertTrue(mentioned.mentions_supplements)

    def test_fetch_statuses_oa_fallback_html_and_wrong_doi_guards(self):
        doi = "10.1007/s00126-026-01457-0"

        # 1. Primary 200 full text
        calls = []
        sess_ok = NS(
            get=lambda u, **kw: calls.append((u, kw)) or NS(status_code=200, text=REAL_STYLE_ARTICLE_XML)
        )
        xml, status, ep = stdm.fetch_springer_tdm_xml(doi, "secret_key/metric", session=sess_ok)
        self.assertEqual((status, ep), ("ok", "xmldata/jats"))
        self.assertIn("<article", xml)
        self.assertEqual(calls[0][1]["params"]["api_key"], "secret_key/metric")

        # 2. HTTP 401 -> invalid_key (must NOT hit openaccess fallback)
        calls_401 = []
        sess_401 = NS(get=lambda u, **kw: calls_401.append(u) or NS(status_code=401, text="denied"))
        xml, status, _ = stdm.fetch_springer_tdm_xml(doi, "bad_key", session=sess_401)
        self.assertEqual(status, "invalid_key")
        self.assertEqual(len(calls_401), 1)

        # 3. HTTP 403 on xmldata/jats -> falls back to openaccess/jats and succeeds for OA paper
        calls_oa = []
        def _oa_fallback_get(u, **kw):
            calls_oa.append(u)
            if "xmldata/jats" in u:
                return NS(status_code=403, text="forbidden")
            return NS(status_code=200, text=REAL_STYLE_ARTICLE_XML)
        xml, status, ep = stdm.fetch_springer_tdm_xml(doi, "oa_only_key", session=NS(get=_oa_fallback_get))
        self.assertEqual((status, ep), ("ok", "openaccess/jats"))
        self.assertEqual(len(calls_oa), 2)

        # 4. Empty <response> on both -> not_entitled
        sess_empty = NS(get=lambda u, **kw: NS(status_code=200, text="<response><records/></response>"))
        xml, status, _ = stdm.fetch_springer_tdm_xml(doi, "oa_key", session=sess_empty)
        self.assertIsNone(xml)
        self.assertEqual(status, "not_entitled")

        # 5. HTML page mistakenly returned (e.g. proxy captive portal) -> rejected as not_found
        sess_html = NS(get=lambda u, **kw: NS(status_code=200, text="<html><body>login</body></html>"))
        xml, status, _ = stdm.fetch_springer_tdm_xml(doi, "k", session=sess_html)
        self.assertIsNone(xml)
        self.assertEqual(status, "not_found")

        # 6. Wrong DOI record returned by API -> rejected as not_found
        wrong_xml = REAL_STYLE_ARTICLE_XML.replace("10.1007/s00126-026-01457-0", "10.1007/s00126-999-99999-9")
        sess_wrong = NS(get=lambda u, **kw: NS(status_code=200, text=wrong_xml))
        xml, status, _ = stdm.fetch_springer_tdm_xml(doi, "k", session=sess_wrong)
        self.assertIsNone(xml)
        self.assertEqual(status, "not_found")

        # 7. Rate limited (429) -> no OA retry
        calls_429 = []
        sess_429 = NS(get=lambda u, **kw: calls_429.append(u) or NS(status_code=429, text="slow down"))
        _, status, _ = stdm.fetch_springer_tdm_xml(doi, "k", session=sess_429)
        self.assertEqual(status, "rate_limited")
        self.assertEqual(len(calls_429), 1)

        # 8. Secret redaction in detail string
        self.assertNotIn("SUPER_SECRET_KEY", stdm._redact_secret("err api_key=SUPER_SECRET_KEY failed", "SUPER_SECRET_KEY"))

    def test_validate_springer_tdm_key(self):
        self.assertEqual(stdm.validate_springer_tdm_key("")["status"], "no_key")

        entitled = stdm.validate_springer_tdm_key(
            "k",
            session=NS(get=lambda u, **kw: NS(status_code=200, text=ZERO_SUPP_CLEAN_XML)),
        )
        self.assertEqual(entitled["status"], "entitled")

        not_ent = stdm.validate_springer_tdm_key(
            "k",
            session=NS(get=lambda u, **kw: NS(status_code=200, text="<response><records/></response>")),
        )
        self.assertEqual(not_ent["status"], "not_entitled")

        inv = stdm.validate_springer_tdm_key(
            "bad",
            session=NS(get=lambda u, **kw: NS(status_code=401, text="")),
        )
        self.assertEqual(inv["status"], "invalid_key")


class TestLocalConfigSpringerKey(unittest.TestCase):
    def test_load_local_skill_config_reads_springer_api_key_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            (fake_home / ".scansci-pdf").mkdir(parents=True)
            (fake_home / ".journal_supp_downloader_profile").mkdir(parents=True)
            (fake_home / ".scansci-pdf" / "config.json").write_text(
                json.dumps({"springer_api_key": "scansci_sp_key"}), encoding="utf-8"
            )
            skill_root = root / "skill"
            skill_root.mkdir()
            (skill_root / ".env").write_text("SPRINGER_API_KEY=dotenv_sp_key\n", encoding="utf-8")

            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SPRINGER_API_KEY", None)
                with patch("os.path.expanduser", side_effect=lambda p: p.replace("~", str(fake_home))):
                    cfg = sf.load_local_skill_config(skill_root=str(skill_root))
                    self.assertEqual(cfg["springer_api_key"], "dotenv_sp_key")

                os.environ["SPRINGER_API_KEY"] = "env_sp_key/metric"
                with patch("os.path.expanduser", side_effect=lambda p: p.replace("~", str(fake_home))):
                    cfg2 = sf.load_local_skill_config(skill_root=str(skill_root))
                    self.assertEqual(cfg2["springer_api_key"], "env_sp_key/metric")


class TestScansciSuppDownloaderSpringerTdm(unittest.TestCase):
    def _make_args(self, url_or_doi, output_dir, **overrides):
        base = dict(
            url_or_doi=url_or_doi,
            output_dir=str(output_dir),
            no_vpn=True,
            no_cookies=True,
            no_api=False,
            headful=False,
            skip_cdn=True,
            max_mmc=5,
            max_misses=2,
            proxy=None,
            tunnel_fail_threshold=3,
            phase_timeout=30.0,
            browser_goto_timeout=10.0,
            browser_fallback_budget=15.0,
            list_only=False,
            oa=False,
            no_oa=True,
            cdp=False,
            cdp_url=None,
            browserskill=False,
            bsk=False,
            bsk_auto=False,
            no_bsk=True,
            no_cdp=True,
            no_auto_headful=True,
            real_chrome=False,
            convert_markdown=False,
        )
        base.update(overrides)
        return NS(**base)

    def test_complete_tdm_hit_downloads_directly_and_skips_browser_and_resolve(self):
        valid_docx = office_archive("docx")
        valid_xlsx = office_archive("xlsx")
        doi = "10.1007/s00126-026-01457-0"
        requested_urls = []

        def _fake_session_get(self_sess, url, **kwargs):
            requested_urls.append(url)
            if "api.springernature.com/xmldata/jats" in url:
                return NS(status_code=200, text=REAL_STYLE_ARTICLE_XML, headers={})
            if url.endswith("MOESM1_ESM.docx"):
                return NS(
                    status_code=200,
                    headers={"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
                    iter_content=lambda chunk_size=8192: iter([valid_docx]),
                )
            if url.endswith("MOESM2_ESM.xlsx"):
                return NS(
                    status_code=200,
                    headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
                    iter_content=lambda chunk_size=8192: iter([valid_xlsx]),
                )
            return NS(status_code=404, headers={}, iter_content=lambda chunk_size=8192: iter([]))

        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(doi, td)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "resolve_doi_url", side_effect=AssertionError("resolve_doi_url should be skipped")), \
                 patch.object(ssd, "fetch_page_html", side_effect=AssertionError("fetch_page_html/browser should be skipped")), \
                 patch("requests.Session.get", _fake_session_get), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)

            out = buf.getvalue()
            self.assertIn("[Tier A: Springer TDM]", out)
            self.assertRegex(out, r"✓ Done: 2/2 files downloaded")
            expected_dir = Path(td) / "Genetic model for fluorite mineralization at the AGS deposit"
            self.assertTrue((expected_dir / "126_2026_1457_MOESM1_ESM.docx").is_file())
            self.assertTrue((expected_dir / "126_2026_1457_MOESM2_ESM.xlsx").is_file())

    def test_list_only_complete_tdm_hit_skips_browser_and_downloads_nothing(self):
        doi = "10.1007/s00126-026-01457-0"
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(doi, td, list_only=True)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "resolve_doi_url", side_effect=AssertionError("resolve_doi_url should be skipped")), \
                 patch.object(ssd, "fetch_page_html", side_effect=AssertionError("fetch_page_html should be skipped")), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=REAL_STYLE_ARTICLE_XML, headers={}),
                 ), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)

            out = buf.getvalue()
            self.assertIn("Discovery complete without browser", out)
            self.assertIn("126_2026_1457_MOESM1_ESM.docx", out)
            self.assertIn("126_2026_1457_MOESM2_ESM.xlsx", out)
            self.assertEqual(list(Path(td).iterdir()), [])

    def test_alt_cdn_prefix_fallback_succeeds_without_browser(self):
        valid_xlsx = office_archive("xlsx")
        doi = "10.1007/978-3-031-12345-6_4"
        tried = []

        def _fake_get(self_sess, url, **kwargs):
            tried.append(url)
            if "api.springernature.com/xmldata/jats" in url:
                return NS(status_code=200, text=CHAPTER_XML, headers={})
            if "/esm/chp%3A" in url:
                return NS(status_code=404, headers={}, iter_content=lambda chunk_size=8192: iter([]))
            if "/esm/art%3A" in url:
                return NS(
                    status_code=200,
                    headers={"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"},
                    iter_content=lambda chunk_size=8192: iter([valid_xlsx]),
                )
            return NS(status_code=404, headers={}, iter_content=lambda chunk_size=8192: iter([]))

        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(doi, td)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "fetch_page_html", side_effect=AssertionError("browser should not run")), \
                 patch("requests.Session.get", _fake_get), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)

            out = buf.getvalue()
            self.assertRegex(out, r"✓ Done: 1/1 files downloaded")
            self.assertTrue(any("/esm/chp%3A" in u for u in tried))
            self.assertTrue(any("/esm/art%3A" in u for u in tried))

    def test_partial_cdn_failure_preserves_succeeded_and_falls_back_to_tier12(self):
        valid_docx = office_archive("docx")
        valid_xlsx = office_archive("xlsx")
        doi = "10.1007/s00126-026-01457-0"
        fetch_called = []

        def _fake_get(self_sess, url, **kwargs):
            if "api.springernature.com/xmldata/jats" in url:
                return NS(status_code=200, text=REAL_STYLE_ARTICLE_XML, headers={})
            if url.endswith("MOESM1_ESM.docx"):
                return NS(
                    status_code=200,
                    headers={"Content-Type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"},
                    iter_content=lambda chunk_size=8192: iter([valid_docx]),
                )
            return NS(status_code=403, headers={}, iter_content=lambda chunk_size=8192: iter([]))

        def _fake_dl(cand, out_dir, *a, **k):
            p = Path(out_dir) / cand.filename
            p.write_bytes(valid_xlsx)
            return str(p)

        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(doi, td)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch("requests.Session.get", _fake_get), \
                 patch.object(ssd, "discover_figshare_by_doi", return_value=([], "")), \
                 patch.object(ssd, "_setup_authenticated_session_and_cookies", return_value=(NS(verify=True), [])), \
                 patch.object(
                     ssd,
                     "fetch_page_html",
                     side_effect=lambda u, *a, **k: fetch_called.append(u) or ("", 503, u),
                 ), \
                 patch.object(ssd, "download_file", side_effect=_fake_dl), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)

            out = buf.getvalue()
            self.assertTrue(fetch_called, "Fallback to Tier 1/2 should run when a CDN download fails")
            self.assertIn("need fallback recovery", out)
            expected_dir = Path(td) / "Genetic model for fluorite mineralization at the AGS deposit"
            self.assertTrue((expected_dir / "126_2026_1457_MOESM1_ESM.docx").is_file())
            self.assertTrue((expected_dir / "126_2026_1457_MOESM2_ESM.xlsx").is_file())
            self.assertRegex(out, r"✓ Done: 2/2 files downloaded")

    def test_partial_tdm_discovery_merges_with_tier12_candidates(self):
        partial_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <response><records>
          <article xmlns:xlink="http://www.w3.org/1999/xlink">
            <front><article-meta>
              <article-id pub-id-type="doi">10.1007/s00126-026-01457-0</article-id>
              <title-group><article-title>Partial TDM Article</article-title></title-group>
            </article-meta></front>
            <body>
              <p>See Supplementary Table S1 and Supplementary Table S2 for datasets.</p>
            </body>
            <back>
              <supplementary-material id="MOESM1">
                <label>Supplementary Table S1</label>
                <media xlink:href="126_2026_1457_Table_S1.xlsx" mimetype="application" mime-subtype="xlsx"/>
              </supplementary-material>
            </back>
          </article>
        </records></response>"""
        page_html = (
            "<html><head><title>Partial TDM Article</title></head><body>"
            "<section id='supplementary'>"
            "<a href='https://static-content.springer.com/esm/art%3A10.1007%2Fs00126-026-01457-0/MediaObjects/126_2026_1457_Table_S2.xlsx'>Supplementary Table S2</a>"
            "</section></body></html>"
        )
        valid_xlsx = office_archive("xlsx")
        dl_seen = []

        def _fake_dl(cand, out_dir, *a, **k):
            dl_seen.append(cand.filename)
            p = Path(out_dir) / cand.filename
            p.write_bytes(valid_xlsx)
            return str(p)

        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00126-026-01457-0", td)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "discover_figshare_by_doi", return_value=([], "")), \
                 patch.object(ssd, "_setup_authenticated_session_and_cookies", return_value=(NS(verify=True), [])), \
                 patch.object(
                     ssd,
                     "fetch_page_html",
                     return_value=(page_html, 200, "https://link.springer.com/article/10.1007/s00126-026-01457-0"),
                 ), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=partial_xml, headers={}),
                 ), \
                 patch.object(ssd, "download_file", side_effect=_fake_dl), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)

            out = buf.getvalue()
            self.assertIn("Partial discovery", out)
            self.assertIn("126_2026_1457_Table_S1.xlsx", dl_seen)
            self.assertIn("126_2026_1457_Table_S2.xlsx", dl_seen)
            self.assertRegex(out, r"✓ Done: 2/2 files downloaded")

    def test_zero_supplements_clean_skips_browser_while_mentions_falls_back(self):
        # 1. Clean zero-supplement full text -> skips browser
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00208-025-03286-4", td)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "fetch_page_html", side_effect=AssertionError("browser should be skipped")), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=ZERO_SUPP_CLEAN_XML, headers={}),
                 ), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)
            self.assertIn("skipping browser", buf.getvalue())

        # 2. Zero candidates BUT mentions Online Resource / ESMHint -> must fall back to Tier 1/2
        fallback_hits = []
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00126-024-09999-1", td, list_only=True)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "discover_figshare_by_doi", return_value=([], "")), \
                 patch.object(ssd, "_setup_authenticated_session_and_cookies", return_value=(NS(verify=True), [])), \
                 patch.object(
                     ssd,
                     "fetch_page_html",
                     side_effect=lambda u, *a, **k: fallback_hits.append(u) or ("<html><title>Paper</title></html>", 200, u),
                 ), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=ZERO_SUPP_WITH_MENTION_XML, headers={}),
                 ), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)
            self.assertTrue(fallback_hits, "Mention of Online Resource / ESMHint must trigger Tier 1/2 fallback")

    def test_no_api_flag_bypasses_springer_tdm(self):
        tdm_called = []
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00126-026-01457-0", td, no_api=True, list_only=True)
            bsk_rt = NS(enabled=False, can_use_for_page=False, can_use_for_fallback=False)
            buf = io.StringIO()
            with patch.object(ssd, "load_config", return_value={"springer_api_key": "test_key"}), \
                 patch.object(ssd, "discover_figshare_by_doi", return_value=([], "")), \
                 patch.object(ssd, "try_springer_tdm_api", side_effect=lambda *a, **k: tdm_called.append(a)), \
                 patch.object(ssd, "resolve_doi_url", return_value="https://link.springer.com/article/10.1007/s00126-026-01457-0"), \
                 patch.object(ssd, "_setup_authenticated_session_and_cookies", return_value=(NS(verify=True), [])), \
                 patch.object(ssd, "fetch_page_html", return_value=("<html><title>Paper</title></html>", 200, "https://link.springer.com/article/10.1007/s00126-026-01457-0")), \
                 redirect_stdout(buf):
                ssd.run_download(args, bsk_rt)
            self.assertEqual(tdm_called, [])


class TestJournalDownloaderSpringerTdm(unittest.TestCase):
    def _make_args(self, url, output_dir, **overrides):
        base = dict(
            url=url,
            output_dir=str(output_dir),
            headful=False,
            solve_cloudflare=True,
            no_cloudflare=False,
            real_chrome=False,
            proxy=None,
            wait_selector=None,
            timeout=30000,
            cdp=False,
            cdp_url=None,
            browserskill=False,
            no_oa=True,
            oa=False,
            no_api=False,
            list_only=False,
            convert_markdown=False,
            phase_timeout=30,
            browser_goto_timeout=15,
            browser_fallback_budget=20,
            no_bsk=True,
            no_cdp=True,
            no_auto_headful=True,
            profile_dir=None,
            no_persistent_profile=True,
        )
        base.update(overrides)
        return NS(**base)

    def test_journal_downloader_complete_tdm_hit_skips_stealthy_fetcher(self):
        valid_docx = office_archive("docx")
        valid_xlsx = office_archive("xlsx")
        doi = "10.1007/s00126-026-01457-0"
        downloaded_urls = []

        def _fake_download(cand, out_dir, **kw):
            downloaded_urls.append(cand.url)
            p = Path(out_dir) / cand.filename
            p.write_bytes(valid_docx if cand.filename.endswith(".docx") else valid_xlsx)
            return str(p)

        with tempfile.TemporaryDirectory() as td:
            args = self._make_args(doi, td)
            buf = io.StringIO()
            with patch.object(jd, "load_local_skill_config", return_value={"springer_api_key": "jd_key"}), \
                 patch.object(jd, "load_saved_cookies", return_value=None), \
                 patch.object(jd, "stealthy_fetch_bounded", side_effect=AssertionError("StealthyFetcher must not run")), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=REAL_STYLE_ARTICLE_XML, headers={}),
                 ), \
                 patch.object(jd, "download_file", side_effect=_fake_download), \
                 redirect_stdout(buf):
                jd.run_download(args, bsk.BrowserSkillRuntime(enabled=False))

            out = buf.getvalue()
            self.assertIn("[Tier A: Springer TDM]", out)
            self.assertIn("skipping browser", out)
            self.assertIn("Done: 2/2 file transfers succeeded", out)
            self.assertEqual(len(downloaded_urls), 2)
            expected_dir = Path(td) / "Genetic model for fluorite mineralization at the AGS deposit"
            cand_json = expected_dir / "supplementary_candidates.json"
            self.assertTrue(cand_json.is_file())
            payload = json.loads(cand_json.read_text(encoding="utf-8"))
            self.assertTrue(payload["complete"])
            self.assertEqual(payload["candidate_count"], 2)

    def test_journal_downloader_zero_supplements_clean_skips_browser(self):
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00208-025-03286-4", td)
            buf = io.StringIO()
            with patch.object(jd, "load_local_skill_config", return_value={"springer_api_key": "jd_key"}), \
                 patch.object(jd, "load_saved_cookies", return_value=None), \
                 patch.object(jd, "stealthy_fetch_bounded", side_effect=AssertionError("StealthyFetcher must not run")), \
                 patch(
                     "requests.Session.get",
                     lambda self_s, u, **kw: NS(status_code=200, text=ZERO_SUPP_CLEAN_XML, headers={}),
                 ), \
                 redirect_stdout(buf):
                jd.run_download(args, bsk.BrowserSkillRuntime(enabled=False))
            out = buf.getvalue()
            self.assertIn("no supplements linked or mentioned; skipping browser", out)
            self.assertIn("No supplementary data links found in Springer TDM full-text XML", out)

    def test_journal_downloader_no_api_bypasses_springer_tdm(self):
        tdm_called = []
        with tempfile.TemporaryDirectory() as td:
            args = self._make_args("10.1007/s00126-026-01457-0", td, no_api=True, list_only=True)
            buf = io.StringIO()
            with patch.object(jd, "load_local_skill_config", return_value={"springer_api_key": "jd_key"}), \
                 patch.object(jd, "load_saved_cookies", return_value=None), \
                 patch.object(jd, "discover_figshare_by_doi", return_value=([], "")), \
                 patch.object(jd, "discover_springer_tdm", side_effect=lambda *a, **k: tdm_called.append(a)), \
                 patch.object(
                     jd,
                     "stealthy_fetch_bounded",
                     return_value=NS(status=200, html_content="<html><title>Paper</title></html>", text="<html><title>Paper</title></html>", url="https://link.springer.com/article/10.1007/s00126-026-01457-0"),
                 ), \
                 redirect_stdout(buf):
                jd.run_download(args, bsk.BrowserSkillRuntime(enabled=False))
            self.assertEqual(tdm_called, [])

    def test_springer_cli_and_test_api_springer_flag(self):
        script = Path(__file__).resolve().parents[1] / "scripts" / "springer_tdm.py"
        test_api_script = Path(__file__).resolve().parents[1] / "scripts" / "test_api.py"
        with tempfile.TemporaryDirectory() as td:
            env = {k: v for k, v in os.environ.items() if k not in ("SPRINGER_API_KEY", "ELSEVIER_API_KEY")}
            env["HOME"] = td
            env["USERPROFILE"] = td
            res = subprocess.run(
                [sys.executable, str(script), "--check", "--json"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(res.returncode, 0)
            data = json.loads(res.stdout)
            self.assertEqual(data["status"], "no_key")

            res2 = subprocess.run(
                [sys.executable, str(test_api_script), "--springer", "--json"],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(res2.returncode, 0)
            data2 = json.loads(res2.stdout)
            self.assertEqual(data2["status"], "no_key")

            # Default test_api.py (no --springer) preserves Elsevier error contract
            res3 = subprocess.run(
                [sys.executable, str(test_api_script)],
                capture_output=True,
                text=True,
                env=env,
            )
            self.assertNotEqual(res3.returncode, 0)
            self.assertIn("ELSEVIER_API_KEY environment variable is not set", res3.stdout)


if __name__ == "__main__":
    unittest.main()
