from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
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
    utciso,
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

    def test_statuspage_json_byte_encodings(self) -> None:
        payload = json.dumps({"status": {"indicator": "major"}})
        for encoding in ("utf-8-sig", "utf-16-le", "utf-16-be"):
            with self.subTest(encoding=encoding):
                result = parse_statuspage_service(payload.encode(encoding), service("Claude"), SAMPLE_TIME)
                self.assertEqual(result.level, "critical")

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

    def test_gemini_source_time_provenance(self) -> None:
        sampled = "2026-06-19T02:00:00Z"
        earlier = "2026-06-19T01:00:00Z"

        def rendered_time(hour: int) -> tuple[str, str]:
            local = f"2026-06-19 {hour + 8:02}:00:00"
            utc = f"2026-06-19 {hour:02}:00:00 UTC"
            return f"{local} Beijing / {utc}", f"{local} 北京时间 / {utc}"

        def field(label: str, en: str, zh: str) -> str:
            return f'>{label}</dt><dd data-i18n-en="{en}" data-i18n-zh="{zh}">{en}</dd>'

        unavailable = ("Unavailable", "暂无数据")
        incident = {
            "id": "g1",
            "service_name": "Gemini",
            "severity": "high",
            "status_impact": "SERVICE_DISRUPTION",
            "begin": earlier,
        }
        cases = [
            ([], False, unavailable, sampled),
            ({"incidents": []}, False, unavailable, sampled),
            ({"incidents": [], "updated_at": None}, False, unavailable, sampled),
            ({"incidents": [], "updated_at": ""}, False, unavailable, sampled),
            ({"incidents": [], "summary": {"updated_at": ""}}, False, unavailable, sampled),
            ({"incidents": [], "updated_at": "not a date"}, False, unavailable, sampled),
            ({"incidents": [], "summary": None}, False, unavailable, sampled),
            (
                {"incidents": [], "summary": {"updated_at": "invalid"}, "updated_at": earlier},
                True, rendered_time(1), earlier,
            ),
            (
                {"incidents": [incident], "updated_at": "2026-06-19T01:30:00"},
                True, rendered_time(1), earlier,
            ),
            ({"incidents": [], "updated_at": earlier}, True, rendered_time(1), earlier),
            ({"incidents": [], "updated_at": sampled}, True, rendered_time(2), sampled),
            ({"incidents": [], "summary": {"updated_at": earlier}}, True, rendered_time(1), earlier),
            ({"incidents": [incident]}, True, rendered_time(1), "2026-06-19T01:00:00Z"),
            ({"incidents": [{**incident, "begin": None}]}, False, unavailable, sampled),
        ]
        for payload, reported, expected, updated_at in cases:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = parse_gemini_service(
                    json.dumps(payload).encode(), service("Gemini", "gemini"), SAMPLE_TIME
                )
                if isinstance(payload, dict) and payload.get("incidents"):
                    self.assertEqual(result.level, "critical")
                write_last_run(root, [result], [])
                render_public_page(root / "last_run.json", root / "public")
                row = json.loads((root / "public/last_run.json").read_text())["services"][0]
                self.assertIs(row.get("updated_at_from_source"), reported)
                self.assertEqual(row["time"], sampled)
                self.assertEqual(row["updated_at"], updated_at)
                html = (root / "public/index.html").read_text(encoding="utf-8")
                self.assertIn(field("Source updated", *expected), html)
                self.assertIn(field("Sampled", *rendered_time(2)), html)

    def test_aws_and_grok_source_time_provenance(self) -> None:
        def field(label: str, en: str, zh: str) -> str:
            return f'>{label}</dt><dd data-i18n-en="{en}" data-i18n-zh="{zh}">{en}</dd>'

        sampled = "2026-06-19T02:00:00Z"
        sampled_display = (
            "2026-06-19 10:00:00 Beijing / 2026-06-19 02:00:00 UTC",
            "2026-06-19 10:00:00 北京时间 / 2026-06-19 02:00:00 UTC",
        )
        earlier = SAMPLE_TIME.replace(hour=1)
        cases = [
            (None, ("Unavailable", "暂无数据")),
            (SAMPLE_TIME, sampled_display),
            (earlier, (
                "2026-06-19 09:00:00 Beijing / 2026-06-19 01:00:00 UTC",
                "2026-06-19 09:00:00 北京时间 / 2026-06-19 01:00:00 UTC",
            )),
        ]
        for stamp, display in cases:
            aws_event = {"service_name": "Amazon Bedrock", "status": "1", "summary": "Increased Error Rates"}
            rss_date = ""
            page_date = ""
            if stamp is not None:
                aws_event["date"] = int(stamp.timestamp())
                rss_date = f"<lastBuildDate>{format_datetime(stamp, usegmt=True)}</lastBuildDate>"
                page_date = f'<script>const lastBuildDate = "{utciso(stamp)}";</script>'
            rss = f"<rss><channel>{rss_date}<item><title>API degraded performance</title></item></channel></rss>"
            page = f"<html>API partial degradation{page_date}</html>"
            results = [
                ("aws", parse_aws_service(json.dumps([aws_event]).encode(), service("AWS", "aws"), SAMPLE_TIME)),
                ("grok rss", parse_grok_service(None, rss.encode(), service("Grok", "grok"), SAMPLE_TIME)),
                ("grok page", parse_grok_service(page.encode(), None, service("Grok", "grok"), SAMPLE_TIME)),
            ]
            for source, result in results:
                with self.subTest(source=source, stamp=stamp), tempfile.TemporaryDirectory() as tmp:
                    self.assertEqual(result.level, "warn")
                    root = Path(tmp)
                    write_last_run(root, [result], [])
                    render_public_page(root / "last_run.json", root / "public")
                    row = json.loads((root / "public/last_run.json").read_text(encoding="utf-8"))["services"][0]
                    self.assertIs(row.get("updated_at_from_source"), stamp is not None)
                    self.assertEqual(row["time"], sampled)
                    self.assertEqual(row["updated_at"], utciso(stamp) if stamp is not None else sampled)
                    html = (root / "public/index.html").read_text(encoding="utf-8")
                    self.assertIn(field("Source updated", *display), html)
                    self.assertIn(field("Sampled", *sampled_display), html)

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

    def test_gemini_collection_failure_has_no_provider_time(self) -> None:
        from unittest import mock
        import monitor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "monitor.db")
            try:
                with (
                    mock.patch("monitor.load_services", return_value=[service("Gemini", "gemini")]),
                    mock.patch("monitor.fetch_with_retry", side_effect=TimeoutError()),
                    mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                ):
                    snapshot = monitor.run_once(store, root / "config", root / "output", root / "public")
            finally:
                store.close()
            row = snapshot["services"][0]
            # A timed-out collection has no provider time: the sampled time must
            # not be presented as source-reported (#48).
            self.assertIs(row.get("updated_at_from_source"), False)
            self.assertEqual(row["time"], row["updated_at"])
            self.assertEqual(row["level"], "unknown")
            page = (root / "public/index.html").read_text(encoding="utf-8")
            self.assertIn('>Source updated</dt><dd data-i18n-en="Unavailable" data-i18n-zh="暂无数据">Unavailable</dd>', page)

    def test_aws_and_grok_collection_failures_have_no_provider_time(self) -> None:
        from unittest import mock
        import monitor

        cases = [
            ("aws", service("AWS", "aws"), "monitor.fetch_with_retry", TimeoutError()),
            ("grok", service("Grok", "grok"), "monitor.collect_service", RuntimeError("boom")),
        ]
        for label, cfg, target, exc in cases:
            with self.subTest(source=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                store = Store(root / "monitor.db")
                try:
                    with (
                        mock.patch("monitor.load_services", return_value=[cfg]),
                        mock.patch(target, side_effect=exc),
                        mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                    ):
                        snapshot = monitor.run_once(store, root / "config", root / "output", root / "public")
                finally:
                    store.close()
                row = snapshot["services"][0]
                self.assertIs(row.get("updated_at_from_source"), False)
                self.assertEqual(row["time"], row["updated_at"])
                self.assertEqual(row["level"], "unknown")
                page = (root / "public/index.html").read_text(encoding="utf-8")
                self.assertIn(
                    '>Source updated</dt><dd data-i18n-en="Unavailable" data-i18n-zh="暂无数据">Unavailable</dd>',
                    page,
                )

    def test_grok_unrecognized_page_preserves_reported_timestamp(self) -> None:
        from unittest import mock
        import monitor

        source_stamp = "2026-06-19T01:00:00Z"
        page = f'<html>unrecognized layout <script>const lastBuildDate = "{source_stamp}";</script></html>'.encode()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "monitor.db")
            try:
                with (
                    mock.patch("monitor.load_services", return_value=[service("Grok", "grok")]),
                    mock.patch("monitor.fetch_with_retry", return_value=page),
                    mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                ):
                    snapshot = monitor.run_once(store, root / "config", root / "output", root / "public")
            finally:
                store.close()
            row = snapshot["services"][0]
            self.assertEqual(row["level"], "unknown")
            self.assertIs(row.get("updated_at_from_source"), True)
            self.assertEqual(row["updated_at"], source_stamp)

    def test_statuspage_recovery_stays_with_the_configured_service(self) -> None:
        from unittest import mock
        import monitor

        config = service("Example")
        for page_name in (config.name, "Example Status", None):
            with self.subTest(page_name=page_name), tempfile.TemporaryDirectory() as tmp:
                page = {} if page_name is None else {"name": page_name}

                def response(indicator: str) -> bytes:
                    return json.dumps({
                        "page": page, "status": {"indicator": indicator}, "incidents": [],
                    }).encode()

                samples = [
                    response("minor"), response("minor"), response("none"),
                    TimeoutError("synthetic timeout"), response("none"), response("none"),
                ]
                root = Path(tmp)
                store = Store(root / "monitor.db")
                try:
                    with (
                        mock.patch("monitor.load_services", return_value=[config]),
                        mock.patch("monitor.fetch_with_retry", side_effect=samples),
                        mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                    ):
                        snapshots = [monitor.run_once(store, root / "config", root / "output", root / "public")
                                     for _ in samples]
                finally:
                    store.close()

                self.assertEqual(
                    [[alert["type"] for alert in row["alerts"]] for row in snapshots],
                    [[], ["alert"], [], [], [], ["recover"]],
                )
                self.assertEqual([row["services"][0]["service"] for row in snapshots], [config.name] * len(samples))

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

    def test_statuspage_resolved_at_without_status_is_excluded(self) -> None:
        payload = {
            "page": {"name": "Claude", "updated_at": "2026-06-19T01:00:00Z"},
            "status": {"indicator": "none"},
            "components": [{"name": "API", "status": "operational"}],
            "incidents": [
                {
                    "id": "inc-resolved",
                    "name": "Resolved API outage",
                    "impact": "major",
                    "resolved_at": "2026-06-19T00:45:00Z",
                    "shortlink": "https://example.com/resolved",
                }
            ],
        }

        result = parse_statuspage_service(json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME)

        self.assertEqual(result.level, "ok")
        self.assertEqual(result.active_incidents, [])
        self.assertIsNone(result.latest_incident_link)

    def test_statuspage_active_incident_without_resolution_is_preserved(self) -> None:
        payload = {
            "page": {"name": "Claude", "updated_at": "2026-06-19T01:00:00Z"},
            "status": {"indicator": "none"},
            "components": [{"name": "API", "status": "operational"}],
            "incidents": [
                {
                    "id": "inc-active",
                    "name": "Active API outage",
                    "status": "investigating",
                    "impact": "major",
                    "shortlink": "https://example.com/active",
                }
            ],
        }

        result = parse_statuspage_service(json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertEqual(len(result.active_incidents), 1)
        self.assertEqual(result.latest_incident_link, "https://example.com/active")

    def test_statuspage_component_severity_is_preserved_without_incidents(self) -> None:
        payload = {
            "page": {"name": "Claude", "updated_at": "2026-06-19T01:00:00Z"},
            "status": {"indicator": "none"},
            "components": [{"name": "API", "status": "major_outage"}],
            "incidents": [],
        }

        result = parse_statuspage_service(json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME)

        self.assertEqual(result.level, "critical")
        self.assertEqual(result.active_incidents, [])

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

    def test_dashboard_incident_title_and_link_stay_aligned(self) -> None:
        from dataclasses import asdict

        older = {
            "id": "inc-old",
            "name": "Older outage",
            "status": "investigating",
            "impact": "minor",
            "created_at": "2026-02-01T00:00:00Z",
            "updated_at": "2026-02-01T12:00:00Z",
            "shortlink": "https://example.com/old",
        }
        newer = {
            "id": "inc-new",
            "name": "Newer outage",
            "status": "identified",
            "impact": "major",
            "created_at": "2026-02-02T00:00:00Z",
            "updated_at": "2026-02-02T12:00:00Z",
            "shortlink": "https://example.com/new",
        }
        newer_no_link = {k: v for k, v in newer.items() if k != "shortlink"}

        for ordered in ([older, newer], [newer, older]):
            payload = {
                "page": {"name": "Claude", "updated_at": "2026-02-02T12:05:00Z"},
                "status": {"indicator": "none"},
                "components": [],
                "incidents": ordered,
            }
            parsed = parse_statuspage_service(
                json.dumps(payload).encode(), service("Claude"), SAMPLE_TIME
            )
            self.assertEqual(parsed.level, "critical")
            self.assertEqual(len(parsed.active_incidents), 2)
            self.assertEqual(parsed.latest_incident_link, "https://example.com/new")

            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                snapshot = root / "snapshot.json"
                snapshot.write_text(json.dumps({"services": [asdict(parsed)], "alerts": []}))
                render_public_page(snapshot, root / "public")
                page = (root / "public/index.html").read_text()
                self.assertIn("Newer outage", page)
                self.assertIn('href="https://example.com/new"', page)
                self.assertIn("Older outage", page)  # full incident table preserved

        no_link_payload = {
            "page": {"name": "Claude", "updated_at": "2026-02-02T12:05:00Z"},
            "status": {"indicator": "none"},
            "components": [],
            "incidents": [older, newer_no_link],
        }
        no_link_parsed = parse_statuspage_service(
            json.dumps(no_link_payload).encode(), service("Claude"), SAMPLE_TIME
        )
        self.assertIsNone(no_link_parsed.latest_incident_link)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"services": [asdict(no_link_parsed)], "alerts": []}))
            render_public_page(snapshot, root / "public")
            page = (root / "public/index.html").read_text()
            self.assertIn("Newer outage", page)
            self.assertNotIn("Incident link", page)

        empty_payload = {
            "page": {"name": "Claude", "updated_at": "2026-02-02T12:05:00Z"},
            "status": {"indicator": "none"},
            "components": [],
            "incidents": [],
        }
        empty_parsed = parse_statuspage_service(
            json.dumps(empty_payload).encode(), service("Claude"), SAMPLE_TIME
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"services": [asdict(empty_parsed)], "alerts": []}))
            render_public_page(snapshot, root / "public")
            page = (root / "public/index.html").read_text()
            self.assertIn("No active incident reported", page)
            self.assertIn("暂无进行中事件", page)
            self.assertNotIn("Incident link", page)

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

    def test_gemini_dashboard_counts_distinct_products_at_highest_severity(self) -> None:
        def incident(product: str, severity: str, number: int) -> dict:
            return {
                "id": f"incident-{number}",
                "affected_products": [{"title": f"Gemini {product}"}],
                "severity": severity,
                "begin": utciso(SAMPLE_TIME),
            }

        reports = [
            incident("A", "medium", 1),
            incident("A", "high", 2),
            incident("B", "medium", 3),
            incident("C", "medium", 4),
            incident("D", "high", 5),
            incident("A", "medium", 6),
        ]
        cases = [
            (reports, "Gemini A critical, Gemini B warn, Gemini C warn, Gemini D critical", ""),
            (list(reversed(reports)), "Gemini A critical, Gemini D critical, Gemini C warn, Gemini B warn", ""),
            ([reports[0], reports[5]], "Gemini A warn", ""),
            (reports + [incident("E", "medium", 7), incident("E", "medium", 8)],
             "Gemini A critical, Gemini B warn, Gemini C warn, Gemini D critical", "1"),
        ]
        for history, expected, overflow in cases:
            with self.subTest(history=history), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                result = parse_gemini_service(json.dumps(history).encode(), service("Gemini", "gemini"), SAMPLE_TIME)
                self.assertEqual(len(result.active_incidents), len(history))
                self.assertEqual(result.level, "critical" if any(i["severity"] == "high" for i in history) else "warn")
                write_last_run(root, [result], [])
                snapshot = json.loads((root / "last_run.json").read_text())
                render_public_page(root / "last_run.json", root / "public")
                self.assertEqual(json.loads((root / "public/last_run.json").read_text()), snapshot)
                self.assertEqual(snapshot["services"][0]["components"], result.components)
                self.assertEqual(snapshot["services"][0]["active_incidents"], result.active_incidents)
                page = (root / "public/index.html").read_text(encoding="utf-8")
                en = expected + (f", plus {overflow} more" if overflow else "")
                zh = expected + (f"，另外 {overflow} 项" if overflow else "")
                self.assertIn(f'data-i18n-en="{en}" data-i18n-zh="{zh}">{en}</dd>', page)

    def test_unusable_incident_collections_become_unknown(self) -> None:
        from unittest import mock
        import monitor

        shared_invalid = [None, {}, {"error": "source unavailable"}, "error", 42, True,
                          [None, "error", 42]]
        cases = [
            ("Gemini", "gemini", parse_gemini_service,
             shared_invalid + [{"incidents": None}, {"incidents": {}},
                               {"incidents": ["error"]}]),
            ("AWS", "aws", parse_aws_service, shared_invalid + [{"incidents": []}]),
        ]
        for name, kind, parser, payloads in cases:
            config = service(name, kind)
            for payload in payloads:
                with self.subTest(service=name, payload=payload), tempfile.TemporaryDirectory() as tmp:
                    raw = json.dumps(payload).encode()
                    with self.assertRaisesRegex(ValueError, "incident collection"):
                        parser(raw, config, SAMPLE_TIME)

                    root = Path(tmp)
                    store = Store(root / "monitor.db")
                    try:
                        with (
                            mock.patch("monitor.load_services", return_value=[config]),
                            mock.patch("monitor.fetch_with_retry", return_value=raw),
                            mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
                            mock.patch("monitor.DEFAULT_REPORT_DIR", root / "reports"),
                        ):
                            snapshot = monitor.run_once(store, root / "config", root / "output", root / "public")
                        row = snapshot["services"][0]
                        self.assertEqual(row["level"], "unknown")
                        self.assertEqual(row["overall_status"], "error")
                        self.assertEqual(row["raw_score"], 50)
                        self.assertEqual(row["confidence"], 0.3)
                        self.assertEqual(row["active_incidents"], [])
                        self.assertIn("incident collection", row["error"])
                        self.assertEqual(snapshot["alerts"], [])
                        self.assertFalse(store.get_state(name)["alert_active"])
                    finally:
                        store.close()

    def test_valid_empty_incident_collections_remain_healthy(self) -> None:
        updated = "2026-06-19T01:00:00Z"
        cases = [
            (parse_gemini_service, service("Gemini", "gemini"), [], 0.95),
            (parse_gemini_service, service("Gemini", "gemini"),
             {"incidents": [], "summary": {"updated_at": updated}}, 0.95),
            (parse_aws_service, service("AWS", "aws"), [], 0.97),
        ]
        for parser, config, payload, confidence in cases:
            with self.subTest(service=config.name, payload=payload):
                result = parser(json.dumps(payload).encode(), config, SAMPLE_TIME)
                self.assertEqual(result.level, "ok")
                self.assertEqual(result.overall_status, "operational")
                self.assertEqual(result.raw_score, 100)
                self.assertEqual(result.confidence, confidence)
                self.assertEqual(result.active_incidents, [])
                if isinstance(payload, dict):
                    self.assertEqual(result.updated_at, updated)

    def test_mixed_incident_collections_preserve_valid_active_records(self) -> None:
        gemini = {"id": "g1", "service_name": "Gemini", "severity": "high"}
        aws = {"arn": "a1", "service_name": "Amazon Bedrock", "status": 3,
               "date": int(SAMPLE_TIME.timestamp())}
        cases = [
            (parse_gemini_service, service("Gemini", "gemini"), [None, gemini], "g1"),
            (parse_gemini_service, service("Gemini", "gemini"),
             {"incidents": [None, gemini]}, "g1"),
            (parse_aws_service, service("AWS", "aws"), [None, aws], "a1"),
        ]
        for parser, config, payload, incident_id in cases:
            with self.subTest(service=config.name, payload=payload):
                result = parser(json.dumps(payload).encode(), config, SAMPLE_TIME)
                self.assertEqual(result.level, "critical")
                self.assertEqual([incident["id"] for incident in result.active_incidents], [incident_id])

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

    def test_grok_rss_status_phrases_with_inline_html_and_nbsp(self) -> None:
        cases = [
            ("Status: RESOLVED", "ok", 0),
            ("Severity: available", "ok", 0),
            ("<strong>Status:</strong> RESOLVED", "ok", 0),
            ("Status:&nbsp;RESOLVED", "ok", 0),
            ("<b>Severity:</b> available", "ok", 0),
            ("Status: Investigating", "critical", 1),
        ]
        for description, expected_level, expected_count in cases:
            with self.subTest(description=description):
                feed = f"""<?xml version="1.0" encoding="UTF-8" ?>
                <rss version="2.0">
                  <channel>
                    <lastBuildDate>Wed, 17 Jun 2026 16:43:50 GMT</lastBuildDate>
                    <item>
                      <title>API service outage</title>
                      <description><![CDATA[{description}]]></description>
                      <pubDate>Wed, 17 Jun 2026 12:13:15 GMT</pubDate>
                    </item>
                  </channel>
                </rss>
                """
                result = parse_grok_service(None, feed.encode(), service("Grok", "grok"), SAMPLE_TIME)
                self.assertEqual(result.level, expected_level)
                self.assertEqual(len(result.active_incidents), expected_count)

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

    def test_grok_latest_link_uses_publication_time_instead_of_feed_order(self) -> None:
        items = [
            "<item><title>API error</title><link>https://example.com/first</link></item>",
            "<item><title>API degraded</title><link>https://example.com/latest</link>"
            "<pubDate>Fri, 19 Jun 2026 01:30:00 GMT</pubDate></item>",
            "<item><title>API outage</title><link>https://example.com/older</link>"
            "<pubDate>Fri, 19 Jun 2026 01:00:00 GMT</pubDate></item>",
        ]
        for entries, expected in [(items, "latest"), (items[:1], "first")]:
            with self.subTest(expected=expected):
                feed = f"<rss><channel>{''.join(entries)}</channel></rss>".encode()
                result = parse_grok_service(None, feed, service("Grok", "grok"), SAMPLE_TIME)
                self.assertEqual(result.latest_incident_link, f"https://example.com/{expected}")
                self.assertEqual(result.active_incidents[0]["name"], "API error")

    def test_grok_severity_uses_active_feed_beyond_display_limit(self) -> None:
        warnings = [
            (f"API degraded performance {number}", "investigating")
            for number in range(1, 32)
        ]
        cases = [
            ("major at 30", 29, "investigating", "critical", 20),
            ("major at 31", 30, "investigating", "critical", 20),
            ("resolved at 31", 30, "resolved", "warn", 70),
            ("warnings only", None, None, "warn", 70),
        ]
        for name, position, category, level, score in cases:
            with self.subTest(name=name):
                entries = warnings.copy()
                if position is not None:
                    entries.insert(position, ("API major outage", category))
                items = "".join(
                    f"<item><title>{title}</title><category>{status}</category></item>"
                    for title, status in entries
                )
                feed = f"<rss><channel>{items}</channel></rss>".encode()

                result = parse_grok_service(None, feed, service("Grok", "grok"), SAMPLE_TIME)

                self.assertEqual(result.level, level)
                self.assertEqual(result.raw_score, score)
                expected_titles = [title for title, status in entries if status != "resolved"][:30]
                self.assertEqual(
                    [incident["name"] for incident in result.active_incidents], expected_titles
                )

    def test_grok_sources_agree_on_explicit_severity(self) -> None:
        config = service("Grok", "grok")
        cases = [
            ("API partial outage", "warn", 70),
            ("API partial degradation", "warn", 70),
            ("API partial&nbsp;outage", "warn", 70),
            ("API major <strong>outage</strong>", "critical", 20),
            ("API degraded performance", "warn", 70),
            ("API partial outage escalated to a major outage", "critical", 20),
        ]
        for description, expected_level, expected_score in cases:
            feed = f"""<rss><channel><item>
              <title>API status update</title><description><![CDATA[{description}]]></description>
              <category>investigating</category>
            </item></channel></rss>""".encode()
            page = f"<html><body>{description}</body></html>".encode()
            for source, page_raw, feed_raw in (("rss", None, feed), ("page", page, None)):
                with self.subTest(source=source, description=description):
                    result = parse_grok_service(page_raw, feed_raw, config, SAMPLE_TIME)
                    self.assertEqual(result.level, expected_level)
                    self.assertEqual(result.raw_score, expected_score)
                    if source == "rss":
                        self.assertEqual([item["severity"] for item in result.active_incidents], [expected_level])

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

    def test_generate_daily_report_escapes_pipes_in_service_table(self) -> None:
        now = datetime(2026, 6, 19, 15, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = Store(tmp_path / "monitor.db")
            try:
                for name, ts, level in (
                    ("Demo", "2026-06-19T06:00:00Z", "ok"),
                    ("Gateway | EU", "2026-06-19T06:00:00Z", "ok"),
                    ("Gateway | EU", "2026-06-19T12:00:00Z", "warn"),
                    ("Gateway | EU | Backup", "2026-06-19T12:00:00Z", "unknown"),
                ):
                    result = self.sample_result()
                    result.service = name
                    result.time = result.updated_at = ts
                    result.level = level
                    store.save_run(result)
                report_dir = tmp_path / "reports"
                summary = generate_daily_report(store, report_dir, now=now)
            finally:
                store.conn.close()

            report_json = json.loads((report_dir / "daily-report-2026-06-19.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json, summary)
            self.assertEqual(set(report_json["services"]), {"Demo", "Gateway | EU", "Gateway | EU | Backup"})
            self.assertEqual(report_json["services"]["Gateway | EU"], {
                "total_checks_24h": 2,
                "measured_checks_24h": 2,
                "ok": 1,
                "warn": 1,
                "critical": 0,
                "unknown": 0,
                "sla": 50.0,
                "latest_status": "warn",
                "latest_at": "2026-06-19T12:00:00Z",
                "recent_incidents": [],
            })

            report_md = (report_dir / "daily-report-2026-06-19.md").read_text(encoding="utf-8")
            table_rows = [line for line in report_md.splitlines() if line.startswith("| ")]
            self.assertEqual(table_rows[1:], [
                "| Demo | 100.00 | 1 | 0 | 0 | 0 | ok |",
                r"| Gateway \| EU | 50.00 | 1 | 1 | 0 | 0 | warn |",
                r"| Gateway \| EU \| Backup | n/a | 0 | 0 | 0 | 1 | unknown |",
            ])
            self.assertIn("### Gateway | EU", report_md.splitlines())

    def test_generate_daily_report_incident_titles_stay_on_one_line_without_changing_json(self) -> None:
        now = datetime(2026, 6, 19, 15, 0, tzinfo=timezone.utc)
        titles = ["First\nline", "Second\r\nline", "Third\rline", "Plain title", None] + [f"Extra {i}" for i in range(7)]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / "monitor.db")
            try:
                result = self.sample_result()
                result.time = result.updated_at = "2026-06-19T06:00:00Z"
                result.active_incidents = [
                    {"id": f"synthetic-{i}", "status": "investigating", **({"name": title} if title is not None else {})}
                    for i, title in enumerate(titles)
                ]
                store.save_run(result)
                summary = generate_daily_report(store, root / "reports", now=now)
            finally:
                store.conn.close()
            incidents = summary["services"][result.service]["recent_incidents"]
            self.assertEqual([item["name"] for item in incidents], titles)
            self.assertTrue(all(item["status"] == "investigating" for item in incidents))
            report_json = json.loads((root / "reports" / "daily-report-2026-06-19.json").read_text(encoding="utf-8"))
            self.assertEqual(report_json, summary)
            markdown = (root / "reports" / "daily-report-2026-06-19.md").read_text(encoding="utf-8")
            incident_lines = [line for line in markdown.splitlines() if line.startswith("- ")]
            self.assertEqual(incident_lines, [
                f"- {inc['time']} | investigating | {title}"
                for inc, title in zip(incidents[:10], ["First line", "Second line", "Third line", "Plain title", ""] + [f"Extra {i}" for i in range(5)])
            ])

    def test_generate_daily_report_multiline_service_names_stay_on_one_line(self) -> None:
        now = datetime(2026, 6, 19, 15, 0, tzinfo=timezone.utc)
        names = ("Alpha\nBeta", "Gamma\r\nDelta", "Epsilon\rZeta", "Plain Service")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = Store(tmp_path / "monitor.db")
            try:
                for name in names:
                    result = self.sample_result()
                    result.service = name
                    result.time = result.updated_at = "2026-06-19T06:00:00Z"
                    result.level = "ok"
                    store.save_run(result)
                report_dir = tmp_path / "reports"
                summary = generate_daily_report(store, report_dir, now=now)
            finally:
                store.conn.close()

            # Original keys are preserved in JSON/storage-facing data.
            self.assertEqual(set(summary["services"]), set(names))

            report_md = (report_dir / "daily-report-2026-06-19.md").read_text(encoding="utf-8")
            lines = report_md.splitlines()
            table_rows = [line for line in lines if line.startswith("| ")][1:]
            self.assertEqual(len(table_rows), len(names))
            for row in table_rows:
                # Seven columns: eight unescaped pipe delimiters.
                self.assertEqual(row.count("|"), 8)
            self.assertIn("| Alpha Beta | 100.00 | 1 | 0 | 0 | 0 | ok |", table_rows)
            self.assertIn("| Gamma Delta | 100.00 | 1 | 0 | 0 | 0 | ok |", table_rows)
            self.assertIn("| Epsilon Zeta | 100.00 | 1 | 0 | 0 | 0 | ok |", table_rows)
            self.assertIn("| Plain Service | 100.00 | 1 | 0 | 0 | 0 | ok |", table_rows)
            for heading in ("### Alpha Beta", "### Gamma Delta", "### Epsilon Zeta", "### Plain Service"):
                self.assertIn(heading, lines)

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

    def test_report_help_explains_utc_cutoff(self) -> None:
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        import monitor

        output = io.StringIO()
        with mock.patch("sys.argv", ["monitor.py", "report", "--help"]), redirect_stdout(output):
            with self.assertRaises(SystemExit) as ctx:
                monitor.main()
        self.assertEqual(ctx.exception.code, 0)
        help_text = " ".join(output.getvalue().split())
        for phrase in ("24 hours", "00:00 UTC", "current UTC time"):
            self.assertIn(phrase, help_text)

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


    def test_dashboard_card_preserves_incident_link_field(self) -> None:
        gemini_item = {
            "service": "Gemini",
            "level": "warn",
            "overall_status": "degraded",
            "time": utciso(SAMPLE_TIME),
            "updated_at": utciso(SAMPLE_TIME),
            "updated_at_from_source": True,
            "confidence": 0.9,
            "anomaly_seconds": 120,
            "latest_incident_link": "https://example.com/gemini-inc",
            "active_incidents": [
                {
                    "id": "gem-1",
                    "name": "Gemini latency spike",
                    "status": "active",
                    "impact": "minor",
                    "updated_at": "2026-02-02T12:00:00Z",
                    "link": "https://example.com/gemini-inc",
                }
            ],
            "components": [],
        }
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"services": [gemini_item], "alerts": []}))
            out = root / "public"
            render_public_page(snapshot, out)
            html = (out / "index.html").read_text(encoding="utf-8")
            start = html.index("<h2>Gemini</h2>")
            end = html.index("</article>", start)
            card_html = html[start:end]
            self.assertIn("Gemini latency spike", card_html)
            self.assertIn('href="https://example.com/gemini-inc"', card_html)


    def test_active_incident_count_preserves_grok_and_aws_display_caps(self) -> None:
        now = int(SAMPLE_TIME.timestamp())
        for kind, cap in (("grok", 30), ("aws", 25)):
            for count in (0, cap, cap + 1):
                with self.subTest(kind=kind, count=count):
                    if kind == "grok":
                        items = "".join(
                            f"<item><title>API {'major outage' if count > cap and i == count - 1 else 'degraded performance'} {i}</title>"
                            f"<guid>fixture-{i}</guid><category>investigating</category></item>"
                            for i in range(count)
                        )
                        items += (
                            "<item><title>API major outage</title><guid>resolved</guid>"
                            "<category>resolved</category></item>"
                        )
                        result = parse_grok_service(
                            None, f"<rss><channel>{items}</channel></rss>".encode(),
                            service("Custom Grok", kind), SAMPLE_TIME,
                        )
                    else:
                        events = [
                            {
                                "arn": f"fixture-{i}", "date": now, "service_name": "Amazon Bedrock",
                                "region_name": f"fixture-{i}",
                                "status": 3 if count > cap and i == count - 1 else 1,
                            }
                            for i in range(count)
                        ] + [
                            {"arn": "resolved", "date": now, "service_name": "Amazon Bedrock", "status": 5},
                            {"arn": "ended", "date": now, "service_name": "Amazon Bedrock", "status": 3, "end": now},
                            {"arn": "stale", "date": now - 31 * 86400, "service_name": "Amazon Bedrock", "status": 3},
                            {"arn": "unrelated", "date": now, "service_name": "Amazon EC2", "status": 3},
                        ]
                        result = parse_aws_service(
                            json.dumps(events).encode(), service("Custom AWS", kind), SAMPLE_TIME,
                        )
                    self.assertEqual([x["id"] for x in result.active_incidents], [
                        f"fixture-{i}" for i in range(min(count, cap))
                    ])
                    self.assertEqual(result.level, "critical" if count > cap else "warn" if count else "ok")
                    self.assertEqual(result.to_payload().get("active_incident_count"), count)
                    self.assert_dashboard_active_count(result.to_payload(), str(count))

    def assert_dashboard_active_count(self, item, expected: str) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "snapshot.json"
            snapshot.write_text(json.dumps({"services": [item], "alerts": []}), encoding="utf-8")
            render_public_page(snapshot, root / "public")
            page = (root / "public/index.html").read_text(encoding="utf-8")
            start = page.index('<div class="score-row">')
            end = page.index("</div>", start)
            score_row = page[start:end]
            self.assertIn(f"<strong>{expected}</strong>", score_row)
            if expected.startswith("≥"):
                self.assertIn("Active (at least)", score_row)
                self.assertIn("进行中（至少）", score_row)
            else:
                self.assertNotIn("Active (at least)", score_row)

    def test_legacy_dashboard_count_is_lower_bound_at_possible_caps(self) -> None:
        row = self.sample_result().to_payload()
        row["service"] = "Custom legacy service"
        row.pop("active_incident_count", None)
        for size in (0, 24, 25, 26, 30, 31):
            with self.subTest(size=size):
                row["active_incidents"] = [{"name": f"fixture-{i}"} for i in range(size)]
                expected = f"≥{size}" if size in (25, 30) else str(size)
                self.assert_dashboard_active_count(row, expected)

    def test_dashboard_count_rejects_malformed_or_inconsistent_values(self) -> None:
        row = self.sample_result().to_payload()
        row["service"] = "Custom capped source"
        row["active_incidents"] = [{"name": f"fixture-{i}"} for i in range(25)]
        for value in (None, True, False, -1, 24, "26", 26.0):
            with self.subTest(value=value):
                row["active_incident_count"] = value
                self.assert_dashboard_active_count(row, "≥25")
        row["active_incident_count"] = 25
        self.assert_dashboard_active_count(row, "25")
        row["active_incident_count"] = 26
        self.assert_dashboard_active_count(row, "26")

    def test_uncapped_and_unavailable_sources_keep_count_semantics(self) -> None:
        # New successful uncapped snapshots explicitly record exact counts even
        # when the number happens to match a capped parser's display limit.
        statuspage = parse_statuspage_service(
            json.dumps({
                "status": {"indicator": "minor"},
                "incidents": [{"id": f"fixture-{i}", "status": "investigating"} for i in range(25)],
            }).encode(), service("Custom Statuspage"), SAMPLE_TIME,
        )
        self.assertEqual(statuspage.to_payload().get("active_incident_count"), 25)
        self.assert_dashboard_active_count(statuspage.to_payload(), "25")
        gemini = parse_gemini_service(
            json.dumps([
                {"id": f"fixture-{i}", "affected_products": [{"title": "Gemini"}],
                 "severity": "medium", "begin": utciso(SAMPLE_TIME)}
                for i in range(30)
            ]).encode(), service("Custom Gemini", "gemini"), SAMPLE_TIME,
        )
        self.assertEqual(gemini.to_payload().get("active_incident_count"), 30)
        self.assert_dashboard_active_count(gemini.to_payload(), "30")

        for page, level in ((None, "unknown"), (b"all systems operational", "ok")):
            with self.subTest(level=level):
                fallback = parse_grok_service(page, None, service("Custom Grok", "grok"), SAMPLE_TIME)
                self.assertEqual(fallback.level, level)
                self.assertNotIn("active_incident_count", fallback.to_payload())
                self.assert_dashboard_active_count(fallback.to_payload(), "0")

    def test_active_incident_count_is_optional_in_public_schema(self) -> None:
        schema = json.loads((Path(__file__).resolve().parents[1] / "docs/schema/last_run.schema.json").read_text())
        row = schema["$defs"]["service"]
        self.assertNotIn("active_incident_count", row["required"])
        self.assertEqual(row["properties"]["active_incident_count"]["type"], "integer")
        self.assertEqual(row["properties"]["active_incident_count"]["minimum"], 0)


class TestLoopIntervalValidation(unittest.TestCase):
    def test_loop_interval_default_and_positive_values(self) -> None:
        from monitor import parse_args

        self.assertEqual(parse_args(["loop"]).interval, 60)
        for raw, expected in (("1", 1), ("30", 30), ("120", 120)):
            with self.subTest(raw=raw):
                self.assertEqual(parse_args(["loop", "--interval", raw]).interval, expected)

    def test_loop_interval_rejects_non_positive_and_non_integer_values(self) -> None:
        import io
        from contextlib import redirect_stderr
        from unittest.mock import patch
        import monitor

        for raw in ("0", "-1", "-60", "abc", "1.5"):
            with self.subTest(raw=raw):
                stderr = io.StringIO()
                with (
                    patch("sys.argv", ["monitor.py", "loop", "--interval", raw]),
                    patch.object(monitor, "Store") as mock_store,
                    patch.object(monitor, "loop_forever") as mock_loop,
                    redirect_stderr(stderr),
                ):
                    with self.assertRaises(SystemExit) as ctx:
                        monitor.main()
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("--interval", stderr.getvalue())
                self.assertIn("positive integer", stderr.getvalue())
                mock_store.assert_not_called()
                mock_loop.assert_not_called()


if __name__ == "__main__":
    unittest.main()
