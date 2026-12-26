"""State transitions, failure recovery and publication boundaries."""

import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import monitor as m


NOW = datetime(2026, 6, 19, 2, tzinfo=timezone.utc)
URL = "https://example.org"
CONFIG = m.ServiceConfig("Demo", "aws", URL, URL)


def sample(level="warn", index=0, name="Demo", incidents=None):
    ts = m.utciso(NOW + timedelta(minutes=index * 5))
    return m.CheckResult(name, ts, level, [], incidents or [], m.score_from_level(level), 0.9, ts, URL, level)


class PersistenceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "monitor.db"
        self.store = m.Store(self.db)
        self.addCleanup(self.store.close)
        self.enterContext(mock.patch("monitor.utcnow", return_value=NOW))

    def run_round(self, result):
        with (
            mock.patch("monitor.load_services", return_value=[CONFIG]),
            mock.patch("monitor.collect_service", return_value=result),
        ):
            return m.run_once(self.store, self.root, self.root, self.root / "public", self.root / "reports")

    def test_escalation_survives_transient_samples_and_restart(self):
        for gap in ("unknown", "ok"):
            with self.subTest(gap=gap):
                for i, level in enumerate(("warn", "warn", gap)):
                    alerts = m.evaluate_transition(self.store, sample(level, i, gap))
                    self.assertEqual([a["type"] for a in alerts], ["alert"] if i == 1 else [])
                store = m.Store(self.db)
                self.addCleanup(store.close)
                critical = sample("critical", 3, gap)
                self.assertEqual([a["type"] for a in m.evaluate_transition(store, critical)], ["escalate"])
                self.assertEqual((critical.first_anomaly_at, critical.anomaly_seconds), (m.utciso(NOW), 900))
                for i, level in enumerate(("unknown", "warn", "critical", "ok"), 4):
                    self.assertEqual(m.evaluate_transition(store, sample(level, i, gap)), [])
                self.assertEqual(m.evaluate_transition(store, sample("ok", 8, gap))[0]["type"], "recover")
                self.assertIsNone(store.get_state(gap)["alert_level"])
                self.assertIsNone(store.get_state(gap)["first_bad_at"])

    def test_unconfirmed_anomaly_cleared_after_unknown_then_ok(self):
        for i, level in enumerate(("warn", "unknown", "ok", "ok")):
            row = sample(level, i)
            self.assertEqual(m.evaluate_transition(self.store, row), [])
            if level == "ok":
                self.assertIsNone(row.first_anomaly_at)
                self.assertIsNone(row.anomaly_seconds)
        next_bad = sample("critical", 4)
        self.assertEqual(m.evaluate_transition(self.store, next_bad), [])
        self.assertEqual(next_bad.first_anomaly_at, next_bad.time)

    def test_legacy_latch_migration_uses_last_alert_and_preserves_epoch_zero(self):
        db = self.root / "legacy.db"
        conn = sqlite3.connect(db)
        conn.execute("""CREATE TABLE service_state (
            service TEXT PRIMARY KEY, level TEXT, consec_bad INTEGER, consec_ok INTEGER,
            alert_active INTEGER, first_bad_at INTEGER, updated_at INTEGER)""")
        conn.execute("INSERT INTO service_state VALUES('Demo', 'unknown', 2, 0, 1, 0, 60)")
        conn.execute("""CREATE TABLE alerts (id INTEGER PRIMARY KEY, service TEXT, ts INTEGER, level TEXT)""")
        conn.execute("INSERT INTO alerts VALUES(1, 'Demo', 0, 'critical')")
        conn.commit()
        conn.close()
        store = m.Store(db)
        self.addCleanup(store.close)
        row = sample("critical")
        self.assertEqual(m.evaluate_transition(store, row), [])
        self.assertEqual(row.first_anomaly_at, "1970-01-01T00:00:00Z")

    def test_migration_does_not_carry_critical_across_recovery(self):
        self.store.save_alert("Demo", "alert", "critical", "old outage", 1)
        self.store.save_alert("Demo", "recover", "ok", "recovered", 2)
        # A new warning committed before the legacy monitor saved its alert.
        self.store.upsert_state("Demo", "warn", 2, 0, 1, 5000)
        self.store.conn.execute("ALTER TABLE service_state DROP COLUMN alert_level")
        migrated = m.Store(self.db)
        self.addCleanup(migrated.close)
        self.assertEqual(migrated.get_state("Demo")["alert_level"], "warn")
        alerts = m.evaluate_transition(migrated, sample("critical"))
        self.assertEqual([a["type"] for a in alerts], ["escalate"])
        self.assertEqual(m.evaluate_transition(migrated, sample("critical", 1)), [])

    def test_migration_falls_back_to_service_level_after_recovery_or_missing_history(self):
        self.store.save_alert("Recovered", "recover", "ok", "recovered", 1)
        for name in ("Recovered", "No history"):
            self.store.upsert_state(name, "critical", 2, 0, 1, 0)
        self.store.conn.execute("ALTER TABLE service_state DROP COLUMN alert_level")
        migrated = m.Store(self.db)
        self.addCleanup(migrated.close)
        for name in ("Recovered", "No history"):
            with self.subTest(service=name):
                self.assertEqual(migrated.get_state(name)["alert_level"], "critical")
                self.assertEqual(m.evaluate_transition(migrated, sample("critical", name=name)), [])

    def test_corrupt_database_fails_without_reinitializing_history(self):
        db = self.root / "broken.db"
        db.write_bytes(b"not a sqlite database")
        with self.assertRaises(sqlite3.DatabaseError):
            m.Store(db)
        self.assertEqual(db.read_bytes(), b"not a sqlite database")

    def test_run_and_alert_failures_roll_back_entire_service(self):
        for method in ("save_run", "save_alert"):
            with self.subTest(method=method):
                if method == "save_alert":
                    self.run_round(sample())
                before = list(self.store.conn.iterdump())
                with mock.patch.object(self.store, method, side_effect=sqlite3.OperationalError("locked")):
                    with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                        self.run_round(sample("critical", 1, incidents=[{"name": "outage"}]))
                self.assertFalse(self.store.conn.in_transaction)
                self.assertEqual(list(self.store.conn.iterdump()), before)
        payload = self.run_round(sample("critical", 2))
        self.assertEqual(payload["alerts"][0]["type"], "alert")
        rows = self.store.conn.execute("SELECT runs.level FROM alerts JOIN runs ON runs.id = alerts.run_id")
        self.assertEqual([r[0] for r in rows], ["critical"])
        stream = [json.loads(line) for line in (self.root / "events.ndjson").read_text().splitlines()]
        self.assertEqual([row["type"] for row in stream], ["sample", "sample", "alert"])

    def test_concurrent_monitors_serialize_alert_decisions_and_events(self):
        ready = threading.Barrier(2)

        def collect(config):
            ready.wait(timeout=5)
            return sample()

        def run():
            store = m.Store(self.db)
            try:
                return m.run_once(store, self.root, self.root, self.root / "public", self.root / "reports")
            finally:
                store.close()

        with (
            mock.patch("monitor.load_services", return_value=[CONFIG]),
            mock.patch("monitor.collect_service", side_effect=collect),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            jobs = [executor.submit(run) for _ in range(2)]
            self.assertEqual(sum(len(job.result()["alerts"]) for job in jobs), 1)
        self.assertEqual(self.store.get_state("Demo")["consec_bad"], 2)
        events = [json.loads(line) for line in (self.root / "events.ndjson").read_text().splitlines()]
        self.assertEqual({row.get("run_id") for row in events}, {1, 2, None})
        self.assertEqual(len(events), 3)

    def test_snapshot_timestamp_matches_stdout_and_error_provenance(self):
        error = urllib.error.HTTPError(URL, 403, "Forbidden", {}, None)
        with (
            mock.patch("monitor.load_services", return_value=[CONFIG]),
            mock.patch("monitor.fetch_with_retry", side_effect=error),
            mock.patch("monitor.utcnow", side_effect=[NOW + timedelta(seconds=i) for i in range(10)]),
        ):
            payload = m.run_once(self.store, self.root, self.root, self.root / "public", self.root / "reports")
        self.assertEqual(payload, json.loads((self.root / "last_run.json").read_text()))
        self.assertEqual(payload, json.loads((self.root / "public/last_run.json").read_text()))
        row = payload["services"][0]
        self.assertEqual((row["confidence"], row["error"]), (0.4, "403 Forbidden"))
        self.assertFalse(row["updated_at_from_source"])
        self.assertEqual(row["updated_at"], row["time"])

    def test_atomic_replace_failure_keeps_old_snapshot_and_cleans_temp(self):
        target = self.root / "last_run.json"
        target.write_text("old")
        files = set(self.root.iterdir())

        def fail(source, destination):
            self.assertEqual(Path(source).parent, self.root)
            self.assertEqual(destination.read_text(), "old")
            self.assertEqual(json.loads(Path(source).read_text())["services"][0]["service"], "Demo")
            raise OSError("disk full")

        with mock.patch("monitor.os.replace", side_effect=fail), self.assertRaisesRegex(OSError, "disk full"):
            m.write_last_run(self.root, [sample()], [])
        self.assertEqual(set(self.root.iterdir()), files)
        self.assertEqual(target.read_text(), "old")

    def test_atomic_output_preserves_restricted_mode_and_discards_partial_writes(self):
        path = self.root / "events.ndjson"
        path.write_bytes(b"original")
        path.chmod(0o600)
        with self.assertRaisesRegex(OSError, "interrupted"):
            with m._atomic_output(path) as stream:
                stream.write(b"partial")
                raise OSError("interrupted")
        self.assertEqual(path.read_bytes(), b"original")
        self.assertFalse(list(self.root.glob("*.tmp")))
        m._atomic_write_text(path, "complete")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.read_text(), "complete")

    def test_event_retention_handles_torn_records_and_cutoff(self):
        path = self.root / "events.ndjson"
        old = {"time": m.utciso(NOW - timedelta(days=30, seconds=1))}
        cutoff = {"ts": m.utciso(NOW - timedelta(days=30))}
        path.write_text(f'{json.dumps(old)}\nnull\n{{}}\n{json.dumps(cutoff)}\n{{"torn"')
        m.append_events_ndjson(self.root, [sample()], [], {"Demo": 17})
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0], cutoff)
        self.assertEqual(records[1]["run_id"], 17)
        self.assertTrue(path.read_bytes().endswith(b"\n"))

    def test_event_size_limit_counts_bytes_and_keeps_whole_newest_records(self):
        path = self.root / "events.ndjson"
        m.append_events_ndjson(self.root, [sample(name="中文")], [], {})
        size = path.stat().st_size
        with mock.patch("monitor.MAX_EVENT_BYTES", size):
            m.append_events_ndjson(self.root, [sample(name="示例")], [], {})
            self.assertEqual(path.stat().st_size, size)
            self.assertEqual(json.loads(path.read_bytes())["service"], "示例")
            path.write_bytes(b"x" * size + b"\n" + path.read_bytes())
            m.append_events_ndjson(self.root, [], [], {})
            self.assertEqual(json.loads(path.read_bytes())["service"], "示例")

    def test_prune_uses_indexes_and_cascades_at_retention_boundary(self):
        for table, index in (("runs", "idx_runs_ts"), ("incidents", "idx_incidents_run_id"), ("alerts", "idx_alerts_ts")):
            names = [r["name"] for r in self.store.conn.execute(f"PRAGMA index_list({table})")]
            self.assertIn(index, names)
        self.assertGreaterEqual(self.store.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        for age in (30, 31):
            row = sample(incidents=[{"name": "incident"}])
            row.time = m.utciso(NOW - timedelta(days=age))
            run_id = self.store.save_run(row)
            with mock.patch("monitor.time.time", return_value=(NOW - timedelta(days=age)).timestamp()):
                self.store.save_alert("Demo", "alert", "warn", "warn", run_id)
        self.store.prune()
        for table in ("runs", "incidents", "alerts"):
            self.assertEqual(self.store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 1)
        self.assertEqual(self.store.conn.execute("SELECT run_id FROM incidents").fetchone()[0], 1)

    def test_per_service_incidents_deduplicate_and_order_timestamp_ties(self):
        self.store.save_run(sample(name="Quiet", incidents=[{"name": "Older"}]))
        for i in range(35):
            self.store.save_run(sample(incidents=[{"id": str(i), "name": str(i)}]))
        self.store.save_run(sample("critical", incidents=[{"id": "34", "name": "latest"}]))
        for bad in ("null", "invalid"):
            self.store.conn.execute("INSERT INTO incidents(run_id,service,payload) VALUES(1,'Quiet',?)", (bad,))
        local = NOW.astimezone(timezone(timedelta(hours=-4)))
        report = m.generate_daily_report(self.store, self.root, local)
        self.assertTrue((self.root / "daily-report-2026-06-19.json").is_file())
        self.assertEqual(report["generated_at"], m.utciso(NOW))
        quiet, busy = report["services"]["Quiet"], report["services"]["Demo"]
        self.assertEqual([i["name"] for i in quiet["recent_incidents"]], ["Older"])
        self.assertEqual(busy["latest_status"], "critical")
        self.assertEqual([i["name"] for i in busy["recent_incidents"]], ["latest"] + list(map(str, range(33, 4, -1))))

    def test_markdown_sanitizes_headings_cells_and_incident_text(self):
        name = "GW\\|EU\n## service"
        title = "Blip\r\n## injected <script> [link](unsafe)"
        self.store.save_run(sample(name=name, incidents=[
            {"name": title, "status": "active\n<script>"},
            {"name": None, "id": "fallback"},
        ]))
        report = m.generate_daily_report(self.store, self.root, NOW)
        self.assertEqual(report["services"][name]["recent_incidents"][1]["name"], title)
        md = (self.root / "daily-report-2026-06-19.md").read_text()
        self.assertIn(r"| GW\\\|EU ## service |", md)
        self.assertIn("&lt;script&gt;", md)
        self.assertIn("fallback", md)
        for forbidden in ("<script>", "\n## injected", "\n## service", "[link](unsafe)", "None"):
            self.assertNotIn(forbidden, md)
