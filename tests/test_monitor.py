from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from monitor import (
    CheckResult,
    ServiceConfig,
    Store,
    evaluate_transition,
    generate_daily_report,
    main,
    parse_args,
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


class ReportDayValidationTests(unittest.TestCase):
    def test_cli_rejects_invalid_day_without_generating_report(self) -> None:
        for bad_day in ("2026-02-30", "bad", ""):
            stderr = io.StringIO()
            with (
                self.subTest(day=bad_day),
                mock.patch("monitor.generate_daily_report") as mocked_report,
                mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
                mock.patch.object(sys, "argv", ["monitor.py", "report", "--day", bad_day]),
                redirect_stderr(stderr),
            ):
                with self.assertRaises(SystemExit) as ctx:
                    main()
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("YYYY-MM-DD", stderr.getvalue())
                mocked_report.assert_not_called()

    def test_run_report_rejects_invalid_day_without_generating_report(self) -> None:
        for bad_day in ("2026-02-30", "bad", "", "2026-2-1", "2026-02-01T00:00:00"):
            with (
                self.subTest(day=bad_day),
                mock.patch("monitor.generate_daily_report") as mocked_report,
                mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
            ):
                with self.assertRaisesRegex(ValueError, "YYYY-MM-DD"):
                    run_report(object(), day=bad_day)  # type: ignore[arg-type]
                mocked_report.assert_not_called()

    def test_cli_and_run_report_accept_valid_leap_day(self) -> None:
        expected = datetime(2024, 2, 29, 0, 0, tzinfo=timezone.utc)
        with (
            mock.patch("monitor.generate_daily_report", return_value={"ok": True}) as mocked_report,
            mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
        ):
            run_report(object(), day="2024-02-29")  # type: ignore[arg-type]
            self.assertEqual(mocked_report.call_args.kwargs["now"], expected)

        args = parse_args(["report", "--day", "2024-02-29"])
        self.assertEqual(args.day, "2024-02-29")

    def test_omitted_day_uses_fixed_utcnow(self) -> None:
        with (
            mock.patch("monitor.generate_daily_report", return_value={"ok": True}) as mocked_report,
            mock.patch("monitor.utcnow", return_value=SAMPLE_TIME),
        ):
            run_report(object(), day=None)  # type: ignore[arg-type]
            self.assertEqual(mocked_report.call_args.kwargs["now"], SAMPLE_TIME)


if __name__ == "__main__":
    unittest.main()
