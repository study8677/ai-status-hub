# Public Output API

The GitHub Pages site publishes static machine-readable files. They are useful for dashboards, automation, and simple integrations.

Base URL:

```text
https://study8677.github.io/ai-status-hub/
```

## Latest Snapshot

```text
GET /last_run.json
GET /output/last_run.json
```

Core fields:

| Field | Meaning |
|---|---|
| `schema_version` | Public snapshot contract version. Current version: `1.0`. |
| `generated_at` | Snapshot generation time in UTC. |
| `services[]` | Normalized service status rows. |
| `alerts[]` | Debounced alert events generated during the run. |

Service row fields:

| Field | Meaning |
|---|---|
| `service` | Service name. |
| `time` | When the monitor sampled the service. |
| `updated_at` | The provider’s update timestamp, or the sampling time when unavailable. |
| `updated_at_from_source` | All four parsers set this to `true` when the timestamp comes from the provider and `false` when it falls back to sampling time. Older snapshots may omit this field. |
| `level` | `ok`, `warn`, `critical`, or `unknown`. |
| `overall_status` | Provider-specific normalized status text. |
| `raw_score` | 100 for OK, 70 for warn, 20 for critical, 50 for unknown. |
| `confidence` | Parser confidence in the current source. |
| `active_incidents` | Official incidents still considered active, capped for display where applicable. |
| `active_incident_count` | Optional full count of qualifying active incidents from the parsed source before any display cap. Absent in older snapshots or when incident data is unavailable. |
| `source_url` | Official source page. |

Grok displays at most 30 incidents and AWS at most 25. When the full count is absent, a list of exactly 25 or 30 may be truncated; the dashboard shows a lower bound (for example, ≥25) without assuming the historical total or relying on a configured service name.

Example:

```bash
curl -s https://study8677.github.io/ai-status-hub/last_run.json \
  | jq -r '.services[] | [.service, .level, .overall_status] | @tsv'
```

Schema:

```text
GET /schema/last_run.schema.json
```

The public files are static GitHub Pages assets. They can be fetched directly from browsers or server-side scripts. Cache freshness follows GitHub Pages/CDN behavior.

## Snapshot Freshness vs Monitor Schedule

The workflow in `.github/workflows/monitor.yml` **requests** a 5-minute schedule, not a freshness guarantee. Scheduled GitHub Actions runs can be delayed, skipped, or fail before publishing, and GitHub Pages/CDN caching can add seconds to minutes of propagation lag.

Clients should therefore inspect `generated_at` (UTC ISO 8601) against their own age limit and keep freshness separate from the last-known provider status. An old or missing `generated_at` does **not** mean a provider is currently experiencing an outage or that it is currently healthy—it only means the snapshot itself is stale or incomplete.

Example freshness check (local or fetched JSON, 15-minute threshold):

```python
from datetime import datetime, timezone
import json

snapshot = json.loads(open("last_run.json", encoding="utf-8").read())
raw_ts = snapshot.get("generated_at")
max_age_seconds = 15 * 60

if not raw_ts:
    freshness = "unknown"
else:
    generated_at = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
    age_seconds = (datetime.now(timezone.utc) - generated_at).total_seconds()
    freshness = "fresh" if age_seconds <= max_age_seconds else "stale"

print({"freshness": freshness, "generated_at": raw_ts})
```

## Event Stream

```text
GET /output/events.ndjson
```

Rolling NDJSON for samples and alert transitions. Each run retains complete records from the last 30 days, up to 25,000,000 bytes, dropping the oldest records when space runs out.

## Daily Reports

```text
GET /reports/daily-report-YYYY-MM-DD.json
GET /reports/daily-report-YYYY-MM-DD.md
```

Reports include the latest sample for up to 30 distinct incidents per service and summarize the last 24 hours from local SQLite state restored through the `gh-pages` branch. The Markdown report prints the exact UTC reporting window (`window.start` to `window.end`) below its heading, because the filename date alone reflects the report cutoff date (which can be midnight UTC or an earlier/later cutoff time during a run).
