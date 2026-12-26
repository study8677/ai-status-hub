"""Malformed provider records, timestamp provenance and safe rendering."""

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import monitor as m


NOW = datetime(2026, 6, 19, 2, 0, 0, 123000, tzinfo=timezone.utc)
URL = "https://example.org"
CONFIG = m.ServiceConfig("Demo", "statuspage", URL, URL)
GROK = m.ServiceConfig("Grok", "grok", URL, URL, URL + "/feed.xml")


def statuspage(**data):
    return m.parse_statuspage_service(json.dumps(data).encode(), CONFIG, NOW)


def gemini(**data):
    return m.parse_gemini_service(json.dumps(data).encode(), CONFIG, NOW)


class ProviderTests(unittest.TestCase):
    def test_decoding_bom_nul_pattern_and_legacy_html(self):
        for encoding in ("utf-8-sig", "utf-16", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding=encoding):
                self.assertEqual(m.read_json('["状态"]'.encode(encoding)), ["状态"])
        page = "<html>café all systems operational!</html>"
        self.assertEqual(m.decode_text(page.encode("latin1")), page)
        self.assertEqual(m.parse_grok_service(page.encode("latin1"), None, GROK, NOW).level, "ok")

    def test_utc_normalization_epoch_and_bounds(self):
        eastern = NOW.astimezone(timezone(timedelta(hours=-4)))
        self.assertEqual(m.utciso(eastern), "2026-06-19T02:00:00Z")
        self.assertEqual(m.utciso(NOW.replace(tzinfo=None)), m.utciso(NOW))
        self.assertEqual(m.utciso(m.utcfromtimestamp(0)), "1970-01-01T00:00:00Z")
        with mock.patch("monitor.time.time", return_value=60):
            self.assertEqual(m.utcfromtimestamp(None).timestamp(), 60)
        for text in ("2026-06-19T02:00:00z", "Fri, 19 Jun 2026 02:00:00 Z"):
            self.assertEqual(m.parse_datetime(text), NOW.replace(microsecond=0))
        self.assertIsNone(m.parse_datetime("0001-01-01T01:00:00+10:00"))
        self.assertEqual(m._display_time("9999-12-31T23:59:59Z"), "-")
        self.assertEqual(m._next_schedule_time("9999-12-31T23:59:59Z"), "-")
        self.assertIn("2026-06-20 00:00:00 UTC", m._next_schedule_time("2026-06-19T23:59:59Z"))

    def test_statuspage_closed_incidents_do_not_raise_severity(self):
        incidents = [
            {"status": "Postmortem", "impact": "major"},
            {"status": "monitoring", "resolved_at": m.utciso(NOW), "impact": "critical"},
            {"status": "resolved", "impact": "major"},
        ]
        result = statuspage(status={"indicator": "none"}, incidents=incidents)
        self.assertEqual((result.level, result.active_incident_count), ("ok", 0))

    def test_statuspage_unknown_indicator_yields_to_known_evidence(self):
        components = [{"name": ["API"], "status": "partial_outage"}] * 2
        self.assertEqual(statuspage(components=components).level, "warn")
        self.assertEqual(statuspage(incidents=[{"impact": "minor"}]).level, "warn")
        self.assertEqual(statuspage(components=components + [{"status": "major_outage"}]).level, "critical")
        self.assertEqual(statuspage(components=components, status={"indicator": "critical"}).level, "critical")

    def test_statuspage_malformed_shapes_report_provider(self):
        for payload in ([], {"status": 1}, {"page": "bad"}, {"status": {"indicator": []}},
                        {"incidents": {}}, {"components": [None]}):
            with self.subTest(payload=payload), self.assertRaisesRegex(ValueError, "Statuspage"):
                m.parse_statuspage_service(json.dumps(payload).encode(), CONFIG, NOW)

    def test_gemini_bad_metadata_falls_back_to_valid_incident_or_sample(self):
        for summary in (None, 42, {"updated_at": "not a timestamp"}):
            row = gemini(summary=summary, incidents=[], updated_at="invalid")
            self.assertFalse(row.updated_at_from_source)
            self.assertEqual(row.updated_at, m.utciso(NOW))
        incident = {"service_name": "Gemini", "external_desc": "High latency", "begin": "2026-06-19T01:00:00Z"}
        closed = dict(incident, end=m.utciso(NOW), severity="high")
        active = dict(incident, modified="bad", affected_products=None)
        row = gemini(incidents=[closed, active], updated_at="bad")
        self.assertEqual((row.level, row.active_incident_count), ("warn", 1))
        self.assertTrue(row.updated_at_from_source)
        self.assertEqual(row.updated_at, incident["begin"])
        self.assertEqual(row.active_incidents[0]["name"], "High latency")

    def test_unsafe_links_are_omitted_from_parsed_incidents(self):
        for link in ("javascript:example", "DATA:,test", "vbscript:test", "//example.org", "java\nscript:test"):
            with self.subTest(link=link):
                self.assertEqual(m._html_link(link, "Open"), "")
                self.assertEqual(m._html_link_i18n(link, "Open", "打开"), "")
                sp = statuspage(incidents=[{"shortlink": link, "url": link}])
                gm = gemini(incidents=[{"service_name": "Gemini", "uri": link}])
                rss = f"<rss><channel><item><title>Outage</title><link>{link}</link></item></channel></rss>"
                gr = m.parse_grok_service(None, rss.encode(), GROK, NOW)
                for result in (sp, gm, gr):
                    self.assertIsNone(result.latest_incident_link)
                    for key in ("url", "link", "shortlink"):
                        self.assertIsNone(result.active_incidents[0].get(key))
        self.assertIn('href="https://example.org/?a=1&amp;b=2"', m._html_link(URL + "/?a=1&b=2", "<Open>"))

    def test_grok_rejects_dtd_before_parsing(self):
        for decl in ('<!DOCTYPE rss [<!ENTITY label "ok">]>', '<!entity label "ok">'):
            for encoding in ("utf-8", "utf-16", "utf-16-be"):
                raw = (decl + "<rss><channel/></rss>").encode(encoding)
                with mock.patch("monitor.ET.fromstring") as parse:
                    self.assertEqual(m._parse_grok_feed(raw), ([], None, False))
                    parse.assert_not_called()

    def test_unsorted_namespaced_rss_latest_link(self):
        items = "".join(
            f"<item><title>Outage</title><pubDate>2026-06-19T0{i}:00:00Z</pubDate><link>{URL}/{i}</link></item>"
            for i in (1, 3, 2)
        )
        feed = f'<rss xmlns="urn:rss"><channel>{items}</channel></rss>'
        row = m.parse_grok_service(None, feed.encode(), GROK, NOW)
        self.assertEqual(row.latest_incident_link, URL + "/3")
        self.assertEqual(row.active_incident_count, 3)
        self.assertFalse(row.updated_at_from_source)
        self.assertEqual(row.updated_at, row.time)

    def test_grok_latest_item_beyond_cap_remains_visible(self):
        old = "<item><title>Intermittent errors</title></item>" * 30
        new = f"""<item><title>{'a' * 1100} outage</title><pubDate>2026-06-19T03:00:00Z</pubDate>
                  <link>{URL}/latest</link></item>"""
        feed = f"<rss><channel>{old}{new}</channel></rss>"
        result = m.parse_grok_service(None, feed.encode(), GROK, NOW)
        self.assertEqual((result.level, result.active_incident_count), ("critical", 31))
        self.assertEqual(len(result.active_incidents), 30)
        latest = m._latest_active_incident(result.active_incidents)
        self.assertEqual(latest["link"], result.latest_incident_link)
        self.assertEqual(len(latest["name"]), 1024)

    def test_grok_page_ignores_scripts_and_styles_but_keeps_build_time(self):
        page = b"""<script>lastBuildDate="2026-06-18T11:00:00Z"; "All systems operational"</script>
                   <style>.all systems operational {}</style><h1>Major&nbsp;<b>Outage</b></h1>"""
        row = m.parse_grok_service(page, None, GROK, NOW)
        self.assertEqual(row.level, "critical")
        self.assertTrue(row.updated_at_from_source)
        self.assertEqual(row.updated_at, "2026-06-18T11:00:00Z")

    def test_grok_unclosed_hidden_blocks_hide_status_until_end_of_page(self):
        for opening in (b"<script>", b'<STYLE media="screen">'):
            with self.subTest(opening=opening):
                page = b"<p>Partial outage</p>" + opening + b"All systems operational"
                self.assertEqual(m.parse_grok_service(page, None, GROK, NOW).level, "warn")

    def test_grok_large_malformed_markup_finishes_within_timeout(self):
        # Isolate parsing so a regression in the regex engine cannot hang the suite.
        parse = """
import sys
from datetime import datetime, timezone
from monitor import ServiceConfig, parse_grok_service

config = ServiceConfig("Grok", "grok", "https://example.org", "https://example.org")
raw = sys.stdin.buffer.read()
page, feed = (raw, None) if sys.argv[1] == "page" else (None, raw)
result = parse_grok_service(page, feed, config, datetime(2026, 6, 19, tzinfo=timezone.utc))
print(result.level, result.active_incident_count)
"""
        size = 1024 * 1024
        brackets = b"<" * size
        feed = (b"<rss><channel><item><description><![CDATA[" + brackets
                + b" Partial <b>outage</b>]]></description></item></channel></rss>")
        cases = [
            ("page", brackets + b" Major outage", b"critical None"),
            ("page", b"<script " * (size // 8) + b" Partial outage", b"warn None"),
            ("page", b"<script>" * (size // 8) + b" Major outage", b"unknown None"),
            ("feed", feed, b"warn 1"),
        ]
        for source, raw, expected in cases:
            with self.subTest(source=source, prefix=raw[:16]):
                process = subprocess.run(
                    [sys.executable, "-B", "-W", "error", "-c", parse, source],
                    cwd=m.ROOT_DIR, input=raw, stdout=subprocess.PIPE, timeout=10, check=True,
                )
                self.assertEqual(process.stdout.strip(), expected)

    def test_grok_collect_prefers_timestamped_feed_and_retains_failures(self):
        feed = b"<rss><channel><lastBuildDate>2026-06-18T11:00:00Z</lastBuildDate></channel></rss>"
        with mock.patch("monitor.fetch_with_retry", return_value=feed) as fetch:
            self.assertEqual(m.collect_service(GROK).level, "ok")
            fetch.assert_called_once_with(GROK.feed_url, timeout=25, retries=3)
        with mock.patch("monitor.fetch_with_retry", return_value=b"<rss><channel/></rss>") as fetch:
            result = m.collect_service(GROK)
            self.assertEqual(result.level, "ok")
            self.assertFalse(result.updated_at_from_source)
            fetch.assert_called_once()
        with mock.patch("monitor.fetch_with_retry", side_effect=[b"broken", b"partial outage"]) as fetch:
            self.assertEqual(m.collect_service(GROK).level, "warn")
            self.assertEqual([call.args[0] for call in fetch.call_args_list], [GROK.feed_url, URL])
        with mock.patch("monitor.fetch_with_retry", side_effect=[TimeoutError("slow"), OSError("offline")]):
            self.assertRegex(m.collect_service(GROK).error, "slow.*offline")
        with mock.patch("monitor.fetch_with_retry", return_value=b"degraded performance"):
            self.assertEqual(m.collect_service(m.ServiceConfig("Grok", "grok", URL, URL)).level, "warn")

    def test_aws_mixed_severities_float_epochs_and_provenance(self):
        raw = json.dumps([
            {"service_name": 33, "summary": "Amazon Lex", "status": 3, "date": str(NOW.timestamp())},
            {"service_name": "Amazon Bedrock", "status": 2},
            {"service_name": "Amazon Q", "status": 4},
            {"service_name": "Amazon Bedrock", "summary": "Regional outage"},
        ]).encode()
        row = m.parse_aws_service(raw, CONFIG, NOW)
        self.assertEqual([m.level_from_indicator(c["status"]) for c in row.components],
                         ["critical", "warn", "warn", "critical"])
        self.assertTrue(row.updated_at_from_source)
        self.assertEqual(row.updated_at, m.utciso(NOW))
        empty = m.parse_aws_service(b"[]", CONFIG, NOW)
        self.assertFalse(empty.updated_at_from_source)
        self.assertEqual(empty.time, empty.updated_at)
        for value in ("inf", "nan", "1e400", True):
            self.assertIsNone(m._epoch_to_datetime(value))

    def test_dashboard_duration_crosses_day_boundary_and_ignores_bad_components(self):
        row = {"service": "Gemini", "anomaly_seconds": 48 * 3600 + 3600, "components": [
            None, {"name": "API", "status": "critical"}, {"name": "API", "status": "warn"},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "input.json"
            for seconds, label in ((48 * 3600 - 1, "47h 59m"), (49 * 3600, "2d 1h")):
                row["anomaly_seconds"] = seconds
                path.write_text(json.dumps({"services": [row]}))
                m.render_public_page(path, root)
                page = (root / "index.html").read_text()
                self.assertIn(f">{label}</strong>", page)
                self.assertIn("API critical", page)
                self.assertNotIn("API warn", page)

    def test_dashboard_escapes_once_and_handles_malformed_legacy_fields(self):
        text = "Pending & <TBD>"
        row = {"service": "Demo", "raw_score": "bad", "confidence": [], "updated_at": text,
               "time": text, "source_url": "data:,test", "active_incidents": [None, {"url": "javascript:test"}]}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshot = root / "input.json"
            public = root / "public"
            for services in (None, [1], [row], [{"raw_score": "nan"}]):
                snapshot.write_text(json.dumps({"services": services, "generated_at": text}))
                m.render_public_page(snapshot, public)
                page = (public / "index.html").read_text()
                self.assertIn('data-i18n-en="Pending &amp; &lt;TBD&gt;"', page)
                self.assertNotIn("&amp;amp;", page)
                self.assertNotIn("<TBD>", page)
                self.assertNotIn('href="javascript:', page)
                self.assertNotIn('href="data:', page)
            snapshot.write_text("[]")
            with self.assertRaisesRegex(ValueError, "snapshot"):
                m.render_public_page(snapshot, public)
