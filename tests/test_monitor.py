from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from monitor import (
    CheckResult,
    ServiceConfig,
    Store,
    evaluate_transition,
    generate_daily_report,
    parse_aws_service,
    parse_gemini_service,
    parse_grok_service,
    parse_statuspage_service,
    render_public_page,
    run_report,
    write_last_run,
)


SAMPLE_TIME = datetime(2026, 6, 19, 2, 0, tzinfo=timezone.utc)


def service(name: str, kind: str = "statuspage") -> ServiceConfig:
    return ServiceConfig(
        name=name,
        kind=kind,
        summary_url=f"https://example.com/{name}",
        source_url=f"https://example.com/{name}",
    )


class MonitorParserTests(unittest.TestCase):
    def sample_result(self) -> CheckResult:
        return CheckResult(
            service="Gemini",
            time="2026-06-19T02:00:00Z",
            overall_status="operational",
            components=[],
            active_incidents=[],
            raw_score=100,
            confidence=0.95,
            updated_at="2026-06-19T02:00:00Z",
            source_url="https://status.cloud.google.com",
            level="ok",
        )

    def test_statuspage_none_indicator_is_ok(self) -> None:
        payload = {
            "page": {"name": "Claude", "updated_at": "2026-06-19T01:00:00Z"},
            "status": {"indicator": "none", "description": "All Systems Operational"},
            "components": [{"name": "API", "status": "operational"}],
            "incidents": [],
        }

        result = parse_statuspage_service(json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME)

        self.assertEqual(result.level, "ok")
        self.assertEqual(result.raw_score, 100)

    def test_statuspage_source_time_and_sample_time(self) -> None:
        sampled = "2026-06-19T02:00:00Z"
        earlier = "2026-06-19T01:00:00Z"
        def rendered_time(hour: int) -> tuple[str, str]:
            local = f"2026-06-19 {hour + 8:02}:00:00"
            utc = f"2026-06-19 {hour:02}:00:00 UTC"
            return f"{local} Beijing / {utc}", f"{local} 北京时间 / {utc}"

        def field(label: str, en: str, zh: str) -> str:
            return f'>{label}</dt><dd data-i18n-en="{en}" data-i18n-zh="{zh}">{en}</dd>'

        cases = [
            ({}, False, ("Unavailable", "暂无数据")),
            ({"updated_at": None}, False, ("Unavailable", "暂无数据")),
            ({"updated_at": "not a timestamp"}, False, ("Unavailable", "暂无数据")),
            ({"updated_at": earlier}, True, rendered_time(1)),
            ({"updated_at": sampled}, True, rendered_time(2)),
        ]
        for page, reported, expected in cases:
            with self.subTest(page=page), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = parse_statuspage_service(
                    json.dumps({"page": page}).encode(), service("Claude"), SAMPLE_TIME,
                )
                write_last_run(root, [result], [])
                render_public_page(root / "last_run.json", root / "public")
                row = json.loads((root / "public/last_run.json").read_text())["services"][0]
                self.assertIs(row.get("updated_at_from_source"), reported)
                self.assertEqual(row["time"], sampled)
                self.assertEqual(row["updated_at"], page["updated_at"] if reported else sampled)
                html = (root / "public/index.html").read_text()
                self.assertIn(field("Source updated", *expected), html)
                self.assertIn(field("Sampled", *rendered_time(2)), html)

    def test_statuspage_error_without_message_has_no_provider_time(self) -> None:
        from unittest import mock
        import monitor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "monitor.db")
            try:
                with (
                    mock.patch("monitor.load_services", return_value=[service("Claude")]),
                    mock.patch("monitor.fetch_with_retry", side_effect=TimeoutError()),
                    mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                ):
                    snapshot = monitor.run_once(store, root / "config", root / "output", root / "public")
            finally:
                store.close()
            row = snapshot["services"][0]
            self.assertIs(row.get("updated_at_from_source"), False)
            self.assertEqual(row["time"], row["updated_at"])
            self.assertEqual(row["level"], "unknown")

    def test_legacy_snapshot_without_timestamp_provenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            row = self.sample_result().to_payload()
            self.assertNotIn("updated_at_from_source", row)
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"services": [row], "alerts": []}))
            render_public_page(snapshot, root / "public")
            page = (root / "public/index.html").read_text()
            self.assertIn('>Source updated</dt><dd data-i18n-en="2026-06-19 10:00:00 Beijing / '
                          '2026-06-19 02:00:00 UTC"', page)

    def test_statuspage_major_active_incident_is_critical(self) -> None:
        payload = {
            "page": {"name": "Claude", "updated_at": "2026-06-19T01:00:00Z"},
            "status": {"indicator": "none"},
            "components": [{"name": "API", "status": "operational"}],
            "incidents": [
                {
                    "id": "inc-1",
                    "name": "API outage",
                    "status": "investigating",
                    "impact": "major",
                    "created_at": "2026-06-19T00:00:00Z",
                    "updated_at": "2026-06-19T00:30:00Z",
                    "shortlink": "https://example.com/inc-1",
                }
            ],
        }

        result = parse_statuspage_service(json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertEqual(result.latest_incident_link, "https://example.com/inc-1")

    def test_gemini_filter_only_keeps_gemini_incidents(self) -> None:
        payload = [
            {
                "id": "network-1",
                "affected_products": [{"title": "Virtual Private Cloud"}],
                "status_impact": "SERVICE_DISRUPTION",
                "severity": "medium",
                "begin": "2026-06-19T00:00:00+00:00",
                "uri": "incidents/network-1",
            },
            {
                "id": "gemini-1",
                "affected_products": [{"title": "Vertex AI Gemini API"}],
                "status_impact": "SERVICE_DISRUPTION",
                "severity": "high",
                "begin": "2026-06-19T00:10:00+00:00",
                "uri": "incidents/gemini-1",
            },
        ]

        result = parse_gemini_service(json.dumps(payload).encode(), service("Gemini", "gemini"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertEqual(len(result.active_incidents), 1)
        self.assertEqual(result.active_incidents[0]["id"], "incidents/gemini-1")
        self.assertEqual(result.latest_incident_link, "https://example.com/incidents/gemini-1")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_last_run(root, [result], [])
            render_public_page(root / "last_run.json", root / "public")
            page = (root / "public/index.html").read_text(encoding="utf-8")
            self.assertIn('href="https://example.com/incidents/gemini-1"', page)

    def test_gemini_preserves_absolute_and_missing_links(self) -> None:
        for uri in ("https://status.cloud.google.com/incidents/123", None, ""):
            with self.subTest(uri=uri):
                incident = {"id": "123", "service_name": "Gemini", "uri": uri}
                result = parse_gemini_service(
                    json.dumps([incident]).encode(), service("Gemini", "gemini"), SAMPLE_TIME
                )
                self.assertEqual(result.active_incidents[0]["link"], uri or None)
                self.assertEqual(result.latest_incident_link, uri or None)

    def test_grok_resolved_rss_with_blocked_page_is_ok(self) -> None:
        feed = """<?xml version="1.0" encoding="UTF-8" ?>
        <rss version="2.0">
          <channel>
            <lastBuildDate>Wed, 17 Jun 2026 16:43:50 GMT</lastBuildDate>
            <item>
              <title>[API] Increased Error rate</title>
              <description><![CDATA[<h3>Status: RESOLVED</h3><p>Severity: available</p>]]></description>
              <pubDate>Wed, 17 Jun 2026 12:13:15 GMT</pubDate>
              <category>available</category>
              <category>resolved</category>
            </item>
          </channel>
        </rss>
        """
        blocked_page = b"<html><title>Attention Required! | Cloudflare</title></html>"

        result = parse_grok_service(blocked_page, feed.encode(), service("Grok", "grok"), SAMPLE_TIME)

        self.assertEqual(result.level, "ok")
        self.assertEqual(result.active_incidents, [])

    def test_grok_unusable_sources_are_unknown(self) -> None:
        cases = [
            (None, None),
            (b"<html><title>Attention Required! | Cloudflare</title></html>", b"not XML"),
            (None, b"<html><body>Access denied</body></html>"),
            (None, b"<rss/>"),
            (b"<html><body>Incident history</body></html>", None),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "monitor.db")
            try:
                for page, feed in cases:
                    with self.subTest(page=page, feed=feed):
                        result = parse_grok_service(page, feed, service("Grok", "grok"), SAMPLE_TIME)
                        self.assertEqual(result.level, "unknown")
                        self.assertEqual(result.overall_status, "error")
                        self.assertEqual(result.raw_score, 50)
                        self.assertEqual(result.confidence, 0.3)
                        self.assertEqual(result.active_incidents, [])
                        self.assertTrue(result.error)
                        self.assertEqual(evaluate_transition(store, result), [])
                self.assertFalse(store.get_state("Grok")["alert_active"])
            finally:
                store.close()

    def test_grok_usable_sources_preserve_status_signals(self) -> None:
        active_feed = b"""<rss version="2.0"><channel><item>
          <title>API major outage</title><category>investigating</category>
        </item></channel></rss>"""
        warn_feed = b"""<rss version="2.0"><channel><item>
          <title>API incident</title><category>investigating</category>
        </item></channel></rss>"""
        cases = [
            (None, b'<rss version="2.0"><channel/></rss>', "ok"),
            (b"<html>Major outage</html>", b'<rss version="2.0"><channel/></rss>', "ok"),
            (b"<html>All systems operational</html>", active_feed, "critical"),
            (None, warn_feed, "warn"),
            (b"<html>All systems are operational</html>", b"invalid", "ok"),
            (b"<html>Major outage</html>", None, "critical"),
            (b"<html>Degraded performance</html>", None, "warn"),
            (b"<html>Partial outage</html>", None, "warn"),
        ]
        for page, feed, expected in cases:
            with self.subTest(page=page, feed=feed):
                result = parse_grok_service(page, feed, service("Grok", "grok"), SAMPLE_TIME)
                self.assertEqual(result.level, expected)
                self.assertIsNone(result.error)

    def test_grok_feed_incident_signals(self) -> None:
        cases = [
            ("API service disruption", "", "investigating", "critical"),
            ("API update", "Degraded performance for API requests", "investigating", "warn"),
            ("API major outage", "", "investigating", "critical"),
            ("Increased API error rate", "", "investigating", "warn"),
            ("Intermittent API responses", "", "investigating", "warn"),
            ("API service disruption", "", "resolved", "ok"),
            ("Scheduled update", "", "announcement", "ok"),
        ]
        for title, description, category, expected in cases:
            with self.subTest(title=title, category=category):
                feed = f"""<rss><channel><item>
                  <title>{title}</title><description>{description}</description>
                  <category>{category}</category>
                </item></channel></rss>""".encode()
                result = parse_grok_service(None, feed, service("Grok", "grok"), SAMPLE_TIME)

                self.assertEqual(result.level, expected)
                self.assertEqual(
                    [(i["name"], i["status"], i["severity"]) for i in result.active_incidents],
                    [] if expected == "ok" else [(title, expected, expected)],
                )

    def test_grok_collect_service_when_both_fetches_fail(self) -> None:
        from unittest import mock
        import monitor

        config = service("Grok", "grok")
        config.feed_url = "https://example.com/feed.xml"
        with mock.patch("monitor.fetch_with_retry", side_effect=RuntimeError("unavailable")) as fetch:
            result = monitor.collect_service(config)

        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(result.level, "unknown")
        self.assertEqual(result.overall_status, "error")
        self.assertTrue(result.error)

    def test_aws_utf16_current_event_uses_event_timestamp_and_status_level(self) -> None:
        recent_timestamp = int(SAMPLE_TIME.timestamp()) - 86400
        payload = [
            {
                "date": str(recent_timestamp),
                "arn": "arn:aws:health:::event/test",
                "region_name": "UAE",
                "status": "3",
                "service": "bedrock-me-central-1",
                "service_name": "Amazon Bedrock",
                "summary": "Increased Error Rates",
                "event_log": [
                    {"summary": "Investigating", "message": "Investigating", "status": 1, "timestamp": recent_timestamp},
                    {"summary": "Update", "message": "Still impacted", "status": 3, "timestamp": recent_timestamp + 1800},
                ],
            }
        ]

        result = parse_aws_service(json.dumps(payload).encode("utf-16"), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertIn("2026-06-18", result.updated_at)
        self.assertEqual(result.active_incidents[0]["latest_message"], "Still impacted")
        self.assertEqual(result.active_incidents[0]["status"], "critical")

    def test_unknown_source_failure_does_not_create_provider_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            store = Store(Path(tmpdir) / "monitor.db")
            try:
                result = CheckResult(
                    service="OpenAI",
                    time="2026-06-19T02:00:00Z",
                    overall_status="error",
                    components=[{"name": "Official source", "status": "unreachable"}],
                    active_incidents=[],
                    raw_score=50,
                    confidence=0.3,
                    updated_at="2026-06-19T02:00:00Z",
                    source_url="https://status.openai.com",
                    level="unknown",
                    error="timeout",
                )

                first = evaluate_transition(store, result)
                second = evaluate_transition(store, result)

                self.assertEqual(first, [])
                self.assertEqual(second, [])
                self.assertEqual(result.level, "unknown")
            finally:
                store.close()

    def test_unknown_source_interrupts_recovery_without_clearing_alert(self) -> None:
        # Two consecutive healthy samples are required even after a source failure.
        samples = [
            ("2026-06-19T02:00:00Z", "warn", [], 0, False),
            ("2026-06-19T02:05:00Z", "warn", ["alert"], 0, True),
            ("2026-06-19T02:10:00Z", "ok", [], 1, True),
            ("2026-06-19T02:15:00Z", "unknown", [], 0, True),
            ("2026-06-19T02:20:00Z", "ok", [], 1, True),
            ("2026-06-19T02:25:00Z", "ok", ["recover"], 2, False),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            store = Store(Path(tmpdir) / "monitor.db")
            try:
                for timestamp, level, event_types, recoveries, active in samples:
                    with self.subTest(timestamp=timestamp, level=level):
                        result = self.sample_result()
                        result.time = result.updated_at = timestamp
                        result.level = level
                        result.overall_status = {
                            "warn": "degraded_performance",
                            "ok": "operational",
                            "unknown": "error",
                        }[level]
                        result.raw_score = {"warn": 75, "ok": 100, "unknown": 50}[level]
                        if level == "unknown":
                            result.error = "timeout"
                            result.confidence = 0.3

                        events = evaluate_transition(store, result)
                        self.assertEqual([event["type"] for event in events], event_types)
                        for event in events:
                            self.assertEqual(event["service"], result.service)
                            self.assertEqual(event["level"], level)
                        state = store.get_state(result.service)
                        self.assertEqual(state["level"], level)
                        self.assertEqual(state["consec_ok"], recoveries)
                        self.assertEqual(bool(state["alert_active"]), active)
                        self.assertEqual(result.consecutive_recoveries, recoveries)
            finally:
                store.close()

    def test_last_run_contains_schema_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            output_dir = Path(tmpdir)

            write_last_run(output_dir, [self.sample_result()], [])
            payload = json.loads((output_dir / "last_run.json").read_text(encoding="utf-8"))

            self.assertEqual(payload["schema_version"], "1.0")
            self.assertEqual(payload["services"][0]["service"], "Gemini")

    def test_public_render_writes_seo_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            output_dir = root / "output"
            public_dir = root / "public"

            write_last_run(output_dir, [self.sample_result()], [])
            render_public_page(output_dir / "last_run.json", public_dir)

            html = (public_dir / "index.html").read_text(encoding="utf-8")
            self.assertIn("AI Status Hub", html)
            self.assertIn('data-lang-button="en"', html)
            self.assertIn('data-lang-button="zh"', html)
            self.assertIn("AI 服务官方状态中心", html)
            self.assertIn("ai-status-hub-language", html)
            for name in ["robots.txt", "sitemap.xml", "favicon.svg", "status.svg", "og.svg", "last_run.json", "schema/last_run.schema.json"]:
                self.assertTrue((public_dir / name).exists(), name)

    def test_public_render_prioritizes_affected_components(self) -> None:
        for level, status in [
            ("warn", "degraded_performance"),
            ("critical", "major_outage"),
            ("ok", "operational"),
        ]:
            with self.subTest(level=level), tempfile.TemporaryDirectory() as tmpdir:
                root = Path(tmpdir)
                result = self.sample_result()
                result.level = level
                result.overall_status = status
                result.components = [
                    {"name": f"Healthy {i}", "status": "operational"} for i in range(1, 5)
                ] + [
                    {"name": "Payments", "status": status},
                    {"name": "Checkout", "status": status},
                ]
                write_last_run(root / "output", [result], [])
                snapshot = root / "output" / "last_run.json"
                public_dir = root / "public"
                render_public_page(snapshot, public_dir)

                page = (public_dir / "index.html").read_text(encoding="utf-8")
                if level == "ok":
                    en = "No affected component reported"
                    zh = "官方源未报告受影响组件"
                else:
                    visible = (
                        f"Payments {status}, Checkout {status}, "
                        "Healthy 1 operational, Healthy 2 operational"
                    )
                    en = f"{visible}, plus 2 more"
                    zh = f"{visible}，另外 2 项"
                self.assertIn(f'data-i18n-en="{en}" data-i18n-zh="{zh}"', page)
                self.assertIn(f'class="service-card {level}"', page)
                self.assertEqual(
                    json.loads((public_dir / "last_run.json").read_text(encoding="utf-8")),
                    json.loads(snapshot.read_text(encoding="utf-8")),
                )

    def test_aws_filters_out_stale_events(self) -> None:
        old_timestamp = "1703980800"
        payload = [
            {
                "date": old_timestamp,
                "arn": "arn:aws:health:us-east-1::event/BEDROCK/stale",
                "region_name": "US East",
                "status": "3",
                "service": "bedrock-us-east-1",
                "service_name": "Amazon Bedrock",
                "summary": "Old incident",
                "event_log": [
                    {"summary": "Old", "message": "Very old", "status": 3, "timestamp": int(old_timestamp)},
                ],
            }
        ]

        result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.level, "ok")
        self.assertEqual(len(result.active_incidents), 0)

    def test_aws_keeps_valid_incidents_when_log_timestamps_are_unavailable(self) -> None:
        recent = int(SAMPLE_TIME.timestamp()) - 86400
        payload = [
            {
                "arn": "unrelated-ec2",
                "date": recent,
                "service_name": "Amazon EC2",
                "status": "3",
                "event_log": [{"timestamp": "unavailable", "message": "EC2 investigation"}],
            },
            {
                "arn": "recent-bedrock",
                "date": recent - 40 * 86400,
                "service_name": "Amazon Bedrock",
                "status": "3",
                "event_log": [
                    {"timestamp": str(recent + 3600), "message": "Newest valid update"},
                    {"timestamp": 253402300800, "message": "Date is out of range"},
                    {"message": "Date missing"},
                    {"timestamp": recent, "message": "Older valid update"},
                    {"timestamp": "unavailable", "message": "Date unavailable"},
                ],
            },
            {
                "arn": "fallback-sagemaker",
                "date": str(recent),
                "service_name": "Amazon SageMaker",
                "status": "2",
                "event_log": [{"message": "Update with no date"}, {"timestamp": None}],
            },
            {
                "arn": "undated-lex",
                "date": "",
                "service_name": "Amazon Lex",
                "status": "2",
                "event_log": [{"timestamp": "unavailable", "message": "No date was reported"}],
            },
        ]

        result = parse_aws_service(json.dumps(payload).encode("utf-16"), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertEqual(result.updated_at, "2026-06-18T03:00:00Z")
        self.assertEqual(
            [(item["id"], item["updated_at"], item["latest_message"]) for item in result.active_incidents],
            [
                ("recent-bedrock", "2026-06-18T03:00:00Z", "Newest valid update"),
                ("fallback-sagemaker", "2026-06-18T02:00:00Z", "Update with no date"),
                ("undated-lex", None, "No date was reported"),
            ],
        )

    def test_aws_invalid_log_timestamps_do_not_disable_stale_event_filtering(self) -> None:
        recent = int(SAMPLE_TIME.timestamp()) - 86400
        stale = recent - 40 * 86400
        failed_date = {"timestamp": 253402300800}
        cases = [
            (recent, [failed_date, {"timestamp": stale}]),
            (stale, [failed_date, {}]),
        ]
        for event_date, event_log in cases:
            with self.subTest(event_date=event_date):
                payload = [{
                    "date": event_date,
                    "service_name": "Amazon Bedrock",
                    "status": "3",
                    "event_log": event_log,
                }]

                result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

                self.assertEqual(result.level, "ok")
                self.assertEqual(result.active_incidents, [])

    def test_aws_filters_non_ai_services(self) -> None:
        recent_timestamp = int(SAMPLE_TIME.timestamp()) - 86400
        payload = [
            {
                "date": str(recent_timestamp),
                "arn": "arn:aws:health:me-central-1::event/EC2/recent",
                "region_name": "UAE",
                "status": "3",
                "service": "ec2-me-central-1",
                "service_name": "Amazon EC2",
                "summary": "EC2 disruption",
                "event_log": [
                    {"summary": "Recent", "message": "EC2 issue", "status": 3, "timestamp": recent_timestamp},
                ],
            },
            {
                "date": str(recent_timestamp),
                "arn": "arn:aws:health:us-east-1::event/SAGEMAKER/recent",
                "region_name": "US East",
                "status": "2",
                "service": "sagemaker-us-east-1",
                "service_name": "Amazon SageMaker",
                "summary": "SageMaker degradation",
                "event_log": [
                    {"summary": "Recent", "message": "SageMaker issue", "status": 2, "timestamp": recent_timestamp},
                ],
            },
        ]

        result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.level, "warn")
        self.assertEqual(len(result.active_incidents), 1)
        self.assertEqual(result.active_incidents[0]["name"], "Amazon SageMaker / US East")

    def test_aws_lex_matches_whole_words_only(self) -> None:
        recent_timestamp = int(SAMPLE_TIME.timestamp()) - 86400
        cases = [
            ("Amazon EC2", "Delayed queries", False),
            ("Amazon EC2", "Delayed complex queries", False),
            ("Amazon EC2", "Flexible instance launch delays", False),
            ("Amazon Lex", "Delayed queries", True),
            ("Amazon EC2", "Impact to Amazon Lex", True),
        ]
        for service_name, summary, is_ai in cases:
            with self.subTest(service_name=service_name, summary=summary):
                payload = [
                    {
                        "date": str(recent_timestamp),
                        "arn": "arn:aws:health:us-east-1::event/TEST/recent",
                        "region_name": "US East",
                        "status": "3",
                        "service": "test-us-east-1",
                        "service_name": service_name,
                        "summary": summary,
                        "event_log": [
                            {"summary": summary, "message": summary, "status": 3, "timestamp": recent_timestamp},
                        ],
                    },
                ]

                result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

                self.assertEqual(len(result.active_incidents), 1 if is_ai else 0)
                self.assertEqual(result.level, "critical" if is_ai else "ok")

    def test_aws_numeric_status_converts_to_human_readable(self) -> None:
        recent_timestamp = int(SAMPLE_TIME.timestamp()) - 86400
        payload = [
            {
                "date": str(recent_timestamp),
                "arn": "arn:aws:health:::event/bedrock-test",
                "region_name": "US East",
                "status": "3",
                "service": "bedrock-us-east-1",
                "service_name": "Amazon Bedrock",
                "summary": "Bedrock issue",
                "event_log": [
                    {"summary": "Testing", "message": "Test", "status": 3, "timestamp": recent_timestamp},
                ],
            }
        ]

        result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.active_incidents[0]["status"], "critical")

    def test_aws_resolved_codes_do_not_need_an_end_time(self) -> None:
        for status in (0, "0", 5, "5"):
            for fields in ({}, {"end": 0}, {"end": "0"}):
                with self.subTest(status=status, fields=fields):
                    event = {
                        "date": int(SAMPLE_TIME.timestamp()),
                        "service_name": "Amazon Bedrock",
                        "summary": "Service disruption",
                        "status": status,
                        **fields,
                    }
                    result = parse_aws_service(json.dumps([event]).encode(), service("AWS", "aws"), SAMPLE_TIME)
                    self.assertEqual(result.active_incidents, [])
                    self.assertEqual(result.overall_status, "operational")

    def test_aws_only_active_events_affect_severity(self) -> None:
        now = int(SAMPLE_TIME.timestamp())
        event = {"date": now, "service_name": "Amazon Bedrock"}
        for code, expected in ((1, "degraded_performance"), (3, "major_outage"), ("3", "major_outage")):
            with self.subTest(code=code):
                payload = [
                    {**event, "status": 0, "summary": "Service outage"},
                    {**event, "status": 3, "end": now},
                    {**event, "status": code, "arn": "active"},
                ]
                result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)
                self.assertEqual(result.overall_status, expected)
                self.assertEqual([item["id"] for item in result.active_incidents], ["active"])

    def test_aws_ended_events_are_filtered(self) -> None:
        payload = [
            {
                "date": "1719630000",
                "end": "1719640000",
                "arn": "arn:aws:health:::event/bedrock-ended",
                "region_name": "US East",
                "status": "0",
                "service": "bedrock-us-east-1",
                "service_name": "Amazon Bedrock",
                "summary": "Resolved issue",
                "event_log": [
                    {"summary": "Resolved", "message": "All good", "status": 0, "timestamp": 1719640000},
                ],
            }
        ]

        result = parse_aws_service(json.dumps(payload).encode(), service("AWS", "aws"), SAMPLE_TIME)

        self.assertEqual(result.level, "ok")
        self.assertEqual(len(result.active_incidents), 0)

    def test_generate_daily_report_uses_exact_24h_window(self) -> None:
        cutoff = datetime(2026, 6, 19, 15, 0, tzinfo=timezone.utc)

        def make_run(ts: str, level: str, incident_name: str | None = None) -> CheckResult:
            incidents = (
                [{"name": incident_name, "status": "investigating", "link": f"https://example.com/{incident_name}"}]
                if incident_name
                else []
            )
            return CheckResult(
                service="Claude",
                time=ts,
                overall_status="operational" if level == "ok" else "degraded",
                components=[],
                active_incidents=incidents,
                raw_score=100 if level == "ok" else 50,
                confidence=0.95,
                updated_at=ts,
                source_url="https://status.anthropic.com",
                level=level,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = Store(tmp_path / "monitor.db")
            try:
                # Before lower cutoff (2026-06-18T15:00:00Z) — must be excluded
                store.save_run(make_run("2026-06-18T14:59:59Z", "critical", "too-old-inc"))
                # Exactly on lower cutoff — must be included
                store.save_run(make_run("2026-06-18T15:00:00Z", "ok"))
                # Inside window: warn with incident + unknown result
                store.save_run(make_run("2026-06-19T06:00:00Z", "warn", "in-window-inc"))
                store.save_run(make_run("2026-06-19T12:00:00Z", "unknown"))
                # Exactly on upper cutoff — must be included (becomes latest)
                store.save_run(make_run("2026-06-19T15:00:00Z", "ok"))
                # After upper cutoff (future during historical replay) — must be excluded
                store.save_run(make_run("2026-06-19T15:00:01Z", "critical", "future-inc"))

                report_dir = tmp_path / "reports"
                summary = generate_daily_report(store, report_dir, now=cutoff)
            finally:
                store.conn.close()

            self.assertEqual(summary["window"]["start"], "2026-06-18T15:00:00Z")
            self.assertEqual(summary["window"]["end"], "2026-06-19T15:00:00Z")

            claude = summary["services"]["Claude"]
            self.assertEqual(claude["total_checks_24h"], 4)
            self.assertEqual(claude["measured_checks_24h"], 3)
            self.assertEqual(claude["ok"], 2)
            self.assertEqual(claude["warn"], 1)
            self.assertEqual(claude["critical"], 0)
            self.assertEqual(claude["unknown"], 1)
            self.assertEqual(claude["sla"], 66.67)
            self.assertEqual(claude["latest_status"], "ok")
            self.assertEqual(claude["latest_at"], "2026-06-19T15:00:00Z")
            self.assertEqual([inc["name"] for inc in claude["recent_incidents"]], ["in-window-inc"])

            report_json = json.loads((report_dir / "daily-report-2026-06-19.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json, summary)

            report_md = (report_dir / "daily-report-2026-06-19.md").read_text(encoding="utf-8")
            self.assertIn(
                "Window (UTC): 2026-06-18T15:00:00Z to 2026-06-19T15:00:00Z",
                report_md.splitlines()[:4],
            )

    def test_generate_daily_report_markdown_distinguishes_midnight_and_non_midnight_windows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = Store(tmp_path / "monitor.db")
            try:
                midnight_dir = tmp_path / "midnight"
                non_midnight_dir = tmp_path / "non-midnight"
                generate_daily_report(store, midnight_dir, now=datetime(2026, 1, 2, 0, 0, tzinfo=timezone.utc))
                generate_daily_report(store, non_midnight_dir, now=datetime(2026, 1, 2, 15, 0, tzinfo=timezone.utc))
            finally:
                store.conn.close()

            midnight_md = (midnight_dir / "daily-report-2026-01-02.md").read_text(encoding="utf-8").splitlines()
            non_midnight_md = (non_midnight_dir / "daily-report-2026-01-02.md").read_text(encoding="utf-8").splitlines()

            self.assertEqual(midnight_md[0], "# Daily status report 2026-01-02")
            self.assertEqual(midnight_md[2], "Window (UTC): 2026-01-01T00:00:00Z to 2026-01-02T00:00:00Z")
            self.assertEqual(non_midnight_md[0], "# Daily status report 2026-01-02")
            self.assertEqual(non_midnight_md[2], "Window (UTC): 2026-01-01T15:00:00Z to 2026-01-02T15:00:00Z")

    def test_generate_daily_report_unavailable_and_zero_sla(self) -> None:
        now = datetime(2026, 6, 19, 15, 0, tzinfo=timezone.utc)

        def make_run(service_name: str, ts: str, level: str) -> CheckResult:
            return CheckResult(
                service=service_name,
                time=ts,
                overall_status="operational" if level == "ok" else "degraded",
                components=[],
                active_incidents=[],
                raw_score=100 if level == "ok" else 50,
                confidence=0.95,
                updated_at=ts,
                source_url="https://example.com",
                level=level,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = Store(tmp_path / "monitor.db")
            try:
                # Only unknown checks: SLA is unavailable, not a measured zero.
                store.save_run(make_run("Claude", "2026-06-19T06:00:00Z", "unknown"))
                store.save_run(make_run("Claude", "2026-06-19T12:00:00Z", "unknown"))
                # One critical plus one unknown: SLA is a measured zero.
                store.save_run(make_run("Gemini", "2026-06-19T06:00:00Z", "critical"))
                store.save_run(make_run("Gemini", "2026-06-19T12:00:00Z", "unknown"))
                report_dir = tmp_path / "reports"
                summary = generate_daily_report(store, report_dir, now=now)
            finally:
                store.conn.close()

            claude = summary["services"]["Claude"]
            self.assertEqual(claude["total_checks_24h"], 2)
            self.assertEqual(claude["measured_checks_24h"], 0)
            self.assertEqual(claude["unknown"], 2)
            self.assertIsNone(claude["sla"])

            gemini = summary["services"]["Gemini"]
            self.assertEqual(gemini["total_checks_24h"], 2)
            self.assertEqual(gemini["measured_checks_24h"], 1)
            self.assertEqual(gemini["unknown"], 1)
            self.assertEqual(gemini["sla"], 0.0)

            report_json = json.loads((report_dir / "daily-report-2026-06-19.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json, summary)
            self.assertIsNone(report_json["services"]["Claude"]["sla"])
            self.assertEqual(report_json["services"]["Gemini"]["sla"], 0.0)

            report_md = (report_dir / "daily-report-2026-06-19.md").read_text(encoding="utf-8")
            self.assertIn("| Claude | n/a | 0 | 0 | 0 | 2 | unknown |", report_md)
            self.assertIn("| Gemini | 0.00 | 0 | 0 | 1 | 1 | unknown |", report_md)

    def test_generate_daily_report_uses_exact_24h_across_dst_transitions(self) -> None:
        ny = ZoneInfo("America/New_York")
        cases = [
            (
                "spring-forward",
                datetime(2026, 3, 8, 15, 0, tzinfo=ny),
                "2026-03-07T19:00:00Z",
                "2026-03-08T19:00:00Z",
                "2026-03-07T18:59:59Z",
                "2026-03-08T19:00:01Z",
                "2026-03-08T10:00:00Z",
            ),
            (
                "fall-back",
                datetime(2026, 11, 1, 15, 0, tzinfo=ny),
                "2026-10-31T20:00:00Z",
                "2026-11-01T20:00:00Z",
                "2026-10-31T19:59:59Z",
                "2026-11-01T20:00:01Z",
                "2026-11-01T10:00:00Z",
            ),
        ]

        def make_run(ts: str, level: str, incident_name: str | None = None) -> CheckResult:
            incidents = (
                [{"name": incident_name, "status": "investigating", "link": f"https://example.com/{incident_name}"}]
                if incident_name
                else []
            )
            return CheckResult(
                service="Claude",
                time=ts,
                overall_status="operational" if level == "ok" else "degraded",
                components=[],
                active_incidents=incidents,
                raw_score=100 if level == "ok" else 50,
                confidence=0.95,
                updated_at=ts,
                source_url="https://status.anthropic.com",
                level=level,
            )

        for label, cutoff, exp_start, exp_end, before_ts, after_ts, inc_ts in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                store = Store(tmp_path / "monitor.db")
                try:
                    store.save_run(make_run(before_ts, "critical", f"{label}-too-old"))
                    store.save_run(make_run(exp_start, "ok"))
                    store.save_run(make_run(inc_ts, "warn", f"{label}-in-window"))
                    store.save_run(make_run(exp_end, "ok"))
                    store.save_run(make_run(after_ts, "critical", f"{label}-future"))
                    summary = generate_daily_report(store, tmp_path / "reports", now=cutoff)
                finally:
                    store.conn.close()

                self.assertEqual(summary["window"]["start"], exp_start)
                self.assertEqual(summary["window"]["end"], exp_end)
                claude = summary["services"]["Claude"]
                self.assertEqual(claude["total_checks_24h"], 3)
                self.assertEqual([inc["name"] for inc in claude["recent_incidents"]], [f"{label}-in-window"])

    def test_run_report_rejects_invalid_dates_without_generating(self) -> None:
        from unittest import mock

        for bad_day in ("2026-02-30", "2026-02- 1", "bad", "2026-2-1", ""):
            with self.subTest(bad_day=bad_day), mock.patch("monitor.generate_daily_report") as gen:
                with self.assertRaises(ValueError):
                    run_report(None, day=bad_day)  # type: ignore[arg-type]
                gen.assert_not_called()

    def test_run_report_accepts_leap_date_and_omitted_day(self) -> None:
        from unittest import mock

        fixed_now = datetime(2026, 6, 19, 12, 30, tzinfo=timezone.utc)
        with (
            mock.patch("monitor.utcnow", return_value=fixed_now),
            mock.patch("monitor.generate_daily_report", return_value={"ok": True}) as gen,
        ):
            run_report(None, day="2024-02-29")  # type: ignore[arg-type]
            self.assertEqual(gen.call_args.kwargs["now"], datetime(2024, 2, 29, 0, 0, tzinfo=timezone.utc))

            run_report(None, day=None)  # type: ignore[arg-type]
            self.assertEqual(gen.call_args.kwargs["now"], fixed_now)

    def test_main_report_invalid_day_exits_nonzero_without_generating(self) -> None:
        import io
        from contextlib import redirect_stderr
        from unittest import mock
        import monitor

        with tempfile.TemporaryDirectory() as tmp:
            for bad_day in ("2026-02-30", "2026-02- 1"):
                with self.subTest(bad_day=bad_day):
                    db_path = Path(tmp) / f"monitor-{abs(hash(bad_day))}.db"
                    stderr = io.StringIO()
                    with (
                        mock.patch("sys.argv", ["monitor.py", "--db", str(db_path), "report", "--day", bad_day]),
                        mock.patch("monitor.generate_daily_report") as gen,
                        redirect_stderr(stderr),
                    ):
                        with self.assertRaises(SystemExit) as ctx:
                            monitor.main()
                    self.assertEqual(ctx.exception.code, 2)
                    self.assertIn(bad_day, stderr.getvalue())
                    self.assertFalse(db_path.exists(), f"DB file should not be created for invalid --day {bad_day!r}")
                    gen.assert_not_called()

    def test_run_once_renders_snapshot_from_requested_output_directory(self) -> None:
        from unittest import mock
        import monitor

        for stale_default in (False, True):
            with self.subTest(stale_default=stale_default), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "custom-output"
                public = root / "public"
                default = root / "default-output"
                reports = root / "reports"
                config = root / "services.json"
                config.write_text(json.dumps({"services": [{
                    "name": "Gemini", "kind": "statuspage",
                    "summary_url": "https://example.com/status"
                }]}), encoding="utf-8")
                result = self.sample_result()
                if stale_default:
                    stale = self.sample_result()
                    stale.service = "Stale provider"
                    write_last_run(default, [stale], [])
                    stale_bytes = (default / "last_run.json").read_bytes()
                store = Store(root / "monitor.db")
                try:
                    with (
                        mock.patch("monitor.collect_service", return_value=result),
                        mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
                        mock.patch("monitor.DEFAULT_OUTPUT_DIR", default),
                        mock.patch("monitor.DEFAULT_REPORT_DIR", reports),
                    ):
                        monitor.run_once(store, config, output, public)
                finally:
                    store.close()

                snapshot = json.loads((output / "last_run.json").read_text(encoding="utf-8"))
                self.assertEqual(snapshot["services"][0]["service"], "Gemini")
                self.assertTrue((output / "events.ndjson").is_file())
                self.assertTrue((public / "index.html").is_file())
                self.assertEqual(json.loads((public / "last_run.json").read_text(encoding="utf-8")), snapshot)
                self.assertIn("<h2>Gemini</h2>", (public / "index.html").read_text(encoding="utf-8"))
                if stale_default:
                    self.assertEqual((default / "last_run.json").read_bytes(), stale_bytes)
                else:
                    self.assertFalse(default.exists())


if __name__ == "__main__":
    unittest.main()
