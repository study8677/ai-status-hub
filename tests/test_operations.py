"""Offline configuration, CLI lifecycle and state restore tests."""

import io
import json
import shutil
import signal
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import monitor as m


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / "config.json"
        self.service = {"name": "Demo", "kind": "statuspage", "summary_url": "https://example.org/api"}

    def load(self, data):
        self.config.write_text(json.dumps(data), encoding="utf-8")
        return m.load_services(self.config)

    def test_default_sources_and_snapshot_schema_contract(self):
        self.assertEqual([s.name for s in m.load_services(m.DEFAULT_CONFIG)], ["OpenAI", "Claude", "Gemini", "Grok", "AWS"])
        responses = [b'{"status":{"indicator":"none"}}'] * 2 + [
            b"[]", b"<rss><channel><lastBuildDate>2026-06-18T11:00:00Z</lastBuildDate></channel></rss>", b"[]"]
        store = m.Store(":memory:")
        self.addCleanup(store.close)
        with mock.patch("monitor.fetch_with_retry", side_effect=responses):
            snapshot = m.run_once(store, m.DEFAULT_CONFIG, self.root, self.root / "public", self.root / "reports")
        schema = json.loads((self.root / "public/schema/last_run.schema.json").read_text())
        self.assertLessEqual(set(schema["required"]), snapshot.keys())
        self.assertEqual(snapshot["schema_version"], "1.0")
        self.assertEqual(len(snapshot["services"]), 5)
        service = schema["$defs"]["service"]
        for row in snapshot["services"]:
            self.assertLessEqual(set(service["required"]), row.keys())
            self.assertIn(row["level"], service["properties"]["level"]["enum"])
            self.assertEqual(row["level"], "ok")
            self.assertIsNotNone(m.parse_datetime(row["time"]))
            self.assertIsInstance(row["updated_at_from_source"], bool)

    def test_reject_bad_config_shapes_and_duplicate_names(self):
        for data in ([], {}, {"services": {}}, {"services": [1]},
                     {"services": [self.service, dict(self.service, name=" Demo ")]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.load(data)

    def test_strict_field_validation_including_disabled_entries(self):
        for key, values in {
            "name": (" ", None), "kind": ("other", []), "enabled": (0, "false"),
            "timeout": (0, True, 0.5), "retries": (-1, "3", False),
            "summary_url": ("file:///invalid", ""), "source_url": ("data:,test", 0),
            "feed_url": ("//example.org", "ftp://example.org"),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value), self.assertRaisesRegex(ValueError, key):
                    self.load({"services": [{**self.service, "enabled": False, key: value}]})

    def test_disabled_services_filtered_and_blank_source_defaults(self):
        for source in ("  ", None):
            services = self.load({"services": [dict(self.service, enabled=False),
                                               dict(self.service, name="Enabled", source_url=source)]})
            self.assertEqual([s.name for s in services], ["Enabled"])
            self.assertEqual(services[0].source_url, self.service["summary_url"])

    def test_interval_must_be_positive(self):
        for value in ("0", "-1", "1.5"):
            with (
                self.subTest(value=value),
                mock.patch("sys.argv", ["monitor.py", "loop", "--interval", value]),
                mock.patch("sys.stderr", new_callable=io.StringIO) as err,
                self.assertRaises(SystemExit) as caught,
            ):
                m.parse_args()
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("--interval", err.getvalue())

    def test_run_and_report_cli_use_explicit_directories(self):
        self.load({"services": [self.service]})
        reports = self.root / "daily"
        args = ["monitor.py", "--config", str(self.config), "--db", str(self.root / "state.db"),
                "--report-dir", str(reports), "--output-dir", str(self.root), "--public-dir", str(self.root / "site")]
        with (
            mock.patch("sys.argv", args + ["run"]),
            mock.patch("monitor.fetch_with_retry", return_value=b'{"status":{"indicator":"none"}}'),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            m.main()
        self.assertEqual(json.loads(out.getvalue()), json.loads((self.root / "last_run.json").read_text()))
        self.assertEqual(len(list(reports.glob("*.md"))), 1)
        with (
            mock.patch("sys.argv", args + ["report", "--day", "2024-02-29"]),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out,
        ):
            m.main()
        self.assertEqual(json.loads(out.getvalue()), json.loads((reports / "daily-report-2024-02-29.json").read_text()))

    def test_loop_retries_after_error_stops_on_signal_and_restores_handlers(self):
        previous = signal.getsignal(signal.SIGTERM)
        calls = []

        def run(*args):
            calls.append(args)
            if len(calls) == 1:
                raise OSError("storage unavailable")
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

        args = ["monitor.py", "--db", ":memory:", "--report-dir", str(self.root), "loop", "--interval", "5"]
        with (
            mock.patch("sys.argv", args),
            mock.patch("monitor.run_once", side_effect=run),
            mock.patch("monitor.time.monotonic", side_effect=[1, 6, 6, 7]),
            mock.patch("sys.stderr", new_callable=io.StringIO) as err,
        ):
            m.main()
        self.assertIn("storage unavailable", err.getvalue())
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[-1][-1], self.root)
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)


@unittest.skipUnless(shutil.which("bash"), "GitHub Actions restore step uses bash")
class RestoreTests(unittest.TestCase):
    def restore(self, failed_step="", code=1):
        workflow = (m.ROOT_DIR / ".github/workflows/monitor.yml").read_text()
        block = workflow.split("Restore monitor state", 1)[1].split("run: |", 1)[1].split("- name:", 1)[0]
        # Stub every git invocation, including branch discovery, without a remote.
        stub = """
        git() {
          echo "$@" >&2
          if [ "$1" = "$fail" ]; then return "$code"; fi
          if [ "$1" = ls-tree ]; then printf 'data\\noutput\\n'; fi
          return 0
        }
        """
        return subprocess.run([shutil.which("bash"), "-c", textwrap.dedent(stub) + textwrap.dedent(block)],
                              env={"fail": failed_step, "code": str(code), "PATH": ""},
                              capture_output=True, text=True, check=False)

    def test_missing_reports_still_restores_database_and_events(self):
        result = self.restore()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("checkout origin/gh-pages -- data", result.stderr)
        self.assertIn("checkout origin/gh-pages -- output", result.stderr)
        self.assertNotIn("checkout origin/gh-pages -- reports", result.stderr)

    def test_only_absent_branch_allows_fresh_start(self):
        result = self.restore("ls-remote", 2)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("fetch", result.stderr)
        for step in ("ls-remote", "fetch", "ls-tree", "checkout"):
            with self.subTest(step=step):
                self.assertEqual(self.restore(step, 128).returncode, 128)
