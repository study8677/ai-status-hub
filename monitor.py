from __future__ import annotations

import argparse
import email.utils
import html
import http.client
import ipaddress
import json
import math
import os
import random
import re
import secrets
import signal
import socket
import sqlite3
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict, deque
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


ROOT_DIR = Path(__file__).resolve().parent
DEFAULT_DB = ROOT_DIR / "data" / "monitor.db"
DEFAULT_OUTPUT_DIR = ROOT_DIR / "output"
DEFAULT_REPORT_DIR = ROOT_DIR / "reports"
DEFAULT_PUBLIC_DIR = ROOT_DIR / "public"
DEFAULT_CONFIG = ROOT_DIR / "services.json"
SCHEMA_VERSION = "1.0"
SITE_URL = "https://study8677.github.io/ai-status-hub/"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(ts: datetime) -> datetime:
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def utciso(ts: Optional[datetime] = None) -> str:
    return _as_utc(ts or utcnow()).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utcfromtimestamp(ts: Optional[int]) -> datetime:
    return datetime.fromtimestamp(int(time.time()) if ts is None else ts, tz=timezone.utc)


def parse_datetime(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    iso = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        try:
            dt = email.utils.parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    try:
        return dt.astimezone(timezone.utc) if dt.utcoffset() is not None else None
    except OverflowError:
        return None


def level_from_indicator(indicator: str) -> str:
    level = (indicator or "").strip().lower()
    if level in {
        "operational",
        "available",
        "ok",
        "none",
        "no_issues",
        "resolved",
        "completed",
        "complete",
        "maintenance",
    }:
        return "ok"
    if level in {
        "minor",
        "degraded_performance",
        "service_disruption",
        "partial_outage",
        "partial_degradation",
        "service_information",
        "watching",
        "monitoring",
        "under_maintenance",
    }:
        return "warn"
    if level in {
        "major",
        "major_outage",
        "critical",
        "disruption",
        "outage",
        "service_outage",
        "down",
    }:
        return "critical"
    return "unknown"


def score_from_level(level: str) -> int:
    return {"ok": 100, "warn": 70, "critical": 20, "unknown": 50}.get(level, 50)


def decode_text(payload: bytes) -> str:
    if payload.startswith((b"\xff\xfe", b"\xfe\xff")):
        return payload.decode("utf-16", errors="replace")
    # JSON, RSS and HTML start with ASCII syntax, including whitespace.
    if len(payload) >= 2 and (payload[0] == 0) != (payload[1] == 0):
        encoding = "utf-16-be" if payload[0] == 0 else "utf-16-le"
        return payload.decode(encoding, errors="replace")
    try:
        return payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        return payload.decode("cp1252", errors="replace")


def read_json(payload: bytes) -> Any:
    return json.loads(decode_text(payload))


def _safe_http_url(url: Any, base: Optional[str] = None) -> Optional[str]:
    if not isinstance(url, str) or re.search(r"[\x00-\x1f\x7f\\]", url):
        return None
    url = url.strip()
    if not url or url.startswith("//") or any(c.isspace() for c in url):
        return None
    try:
        if base:
            url = urllib.parse.urljoin(base, url)
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username is not None or "%" in parts.netloc or parts.port == 0):
            return None
    except ValueError:
        return None
    return url


MAX_RESPONSE_BYTES = 10 * 1024 * 1024
MAX_REDIRECTS = 5


def _public_connection(address, timeout, source_address):
    # Connect to the checked numeric address, keeping the original host for
    # HTTP Host and TLS hostname verification. Never resolve a name twice.
    host, port = address
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for *_, sockaddr in addresses:
        ip = ipaddress.ip_address(sockaddr[0])
        if not ip.is_global or ip.is_multicast or ip.is_reserved or (ip.version == 6 and ip.is_site_local):
            raise ValueError("non-public fetch address")
    last_error = OSError("no addresses found")
    for *_, sockaddr in addresses:
        try:
            return socket.create_connection(sockaddr[:2], timeout, source_address)
        except OSError as exc:
            last_error = exc
    raise last_error


def http_get(url: str, timeout: int = 25, accept_json: bool = False) -> bytes:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; AIStatusMonitor/1.0)",
        "Accept": "application/json, text/plain, */*" if accept_json else "*/*",
    }
    url = _safe_http_url(url)
    if not url:
        raise ValueError("expected an absolute HTTP(S) URL")
    origin = urllib.parse.urlsplit(url)
    local = origin.hostname in {"127.0.0.1", "::1"}
    for hop in range(MAX_REDIRECTS + 1):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme == "https":
            conn = http.client.HTTPSConnection(
                parts.hostname, parts.port or 443, timeout=timeout, context=ssl.create_default_context()
            )
        else:
            conn = http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)
        # An explicitly configured loopback URL may only redirect locally
        # while it stays on the original scheme, host and port.
        local = local and parts.scheme == origin.scheme and parts.netloc == origin.netloc
        if not local:
            conn._create_connection = _public_connection
        target = parts.path or "/"
        if parts.query:
            target += "?" + parts.query
        with closing(conn):
            conn.request("GET", target, headers=headers)
            with conn.getresponse() as response:
                if response.status in (301, 302, 303, 307, 308):
                    location = response.getheader("Location")
                    if not location or hop == MAX_REDIRECTS:
                        raise ValueError("missing redirect location or too many redirects")
                    next_url = _safe_http_url(urllib.parse.urljoin(url, location))
                    if not next_url or (parts.scheme == "https" and urllib.parse.urlsplit(next_url).scheme != "https"):
                        raise ValueError("unsafe redirect")
                    url = next_url
                    continue
                if not 200 <= response.status < 300:
                    raise urllib.error.HTTPError(url, response.status, response.reason, response.headers, None)
                data = response.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise ValueError("response exceeds max size")
                if response.length:
                    raise http.client.IncompleteRead(data, response.length)
                return data


def fetch_with_retry(url: str, timeout: int = 25, retries: int = 3, accept_json: bool = False) -> bytes:
    for attempt in range(max(1, retries)):
        retry_after = None
        try:
            return http_get(url, timeout=timeout, accept_json=accept_json)
        except urllib.error.HTTPError as exc:
            exc.close()
            if attempt + 1 >= retries or (exc.code < 500 and exc.code not in (408, 429)):
                raise
            retry_after = ((exc.headers or {}).get("Retry-After") or "").strip()
        except (OSError, http.client.HTTPException) as exc:
            if attempt + 1 >= retries or isinstance(exc, ssl.SSLCertVerificationError):
                detail = type(exc).__name__
                if message := str(exc).strip():
                    detail += f": {message}"
                raise RuntimeError(f"fetch failed for {url} on attempt {attempt + 1}: {detail}") from exc
        delay = min(8, 2 ** min(attempt, 3)) + random.uniform(0, 0.35)
        if retry_after:
            if retry_after.isascii() and retry_after.isdigit():
                delay = min(30, float(retry_after))
            elif until := parse_datetime(retry_after):
                delay = min(30, max(0, (until - utcnow()).total_seconds()))
        time.sleep(delay)


@dataclass
class ServiceConfig:
    name: str
    kind: str
    summary_url: str
    source_url: str
    feed_url: Optional[str] = None
    enabled: bool = True
    timeout: int = 25
    retries: int = 3


@dataclass
class CheckResult:
    service: str
    time: str
    overall_status: str
    components: List[Dict[str, Any]]
    active_incidents: List[Dict[str, Any]]
    raw_score: int
    confidence: float
    updated_at: str
    source_url: str
    level: str = "unknown"
    error: Optional[str] = None
    first_anomaly_at: Optional[str] = None
    consecutive_anomalies: int = 0
    consecutive_recoveries: int = 0
    anomaly_seconds: Optional[int] = None
    latest_incident_link: Optional[str] = None
    updated_at_from_source: Optional[bool] = None
    active_incident_count: Optional[int] = None

    def to_payload(self) -> Dict[str, Any]:
        payload = asdict(self)
        if self.updated_at_from_source is None:
            del payload["updated_at_from_source"]
        if self.active_incident_count is None:
            del payload["active_incident_count"]
        payload["time"] = self.time
        return payload


def _coerce_list(value: Any) -> List[Dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [x for x in value if isinstance(x, dict)]


def _require_records(value: Any, label: str) -> List[Dict[str, Any]]:
    # An explicit empty array is a valid healthy feed. Unsupported shapes
    # and nonempty arrays with no records must reach the unknown-source path.
    if not isinstance(value, list):
        raise ValueError(f"{label} must be an array")
    records = _coerce_list(value)
    if value and not records:
        raise ValueError(f"{label} contains no usable records")
    return records


def _incident_is_active(incident: Dict[str, Any]) -> bool:
    ended = incident.get("resolved_at") or incident.get("end") or incident.get("resolved") or incident.get("closed_at")
    if ended:
        return False
    status = str(incident.get("status") or incident.get("state") or incident.get("status_impact") or "").strip().lower()
    if status in {"resolved", "closed", "complete", "completed", "postmortem"}:
        return False
    return True


def _latest_active_incident(incidents: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    dict_incidents = [inc for inc in incidents if isinstance(inc, dict)]
    if not dict_incidents:
        return None
    latest_ts = None
    latest_inc = dict_incidents[0]
    for inc in dict_incidents:
        dt = parse_datetime(inc.get("updated_at"))
        if dt and (latest_ts is None or dt > latest_ts):
            latest_ts = dt
            latest_inc = inc
    return latest_inc


def _grok_explicit_level(text: str) -> Optional[str]:
    if any(phrase in text for phrase in ("major outage", "service disruption", "service outage")):
        return "critical"
    if any(phrase in text for phrase in ("partial outage", "partial degradation")):
        return "warn"
    return None


def _normalize_status_from_feed_text(text: str) -> str:
    t = (text or "").lower()
    explicit = _grok_explicit_level(t)
    if explicit:
        return explicit
    if "outage" in t:
        return "critical"
    if "degraded" in t or "intermittent" in t or "incident" in t or "error" in t:
        return "warn"
    return "ok"


def _unique_components(components: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    seen = set()
    result = []
    for comp in components:
        key = (comp.get("name"), comp.get("status"))
        if key in seen:
            continue
        seen.add(key)
        result.append(comp)
    return result


def parse_statuspage_service(raw: bytes, config: ServiceConfig, sample_time: datetime) -> CheckResult:
    data = read_json(raw)
    if not isinstance(data, dict):
        raise ValueError("Statuspage response must be an object")
    status_payload = data.get("status", {})
    page = data.get("page", {})
    if not isinstance(status_payload, dict) or not isinstance(page, dict):
        raise ValueError("Statuspage status and page must be objects")
    indicator = status_payload.get("indicator", "unknown")
    if not isinstance(indicator, str):
        raise ValueError("Statuspage indicator must be a string")
    indicator = indicator.strip().lower() or "unknown"
    overall_level = level_from_indicator(indicator)

    components = [
        {
            "name": str(comp.get("name") or "Unknown"),
            "status": str(comp.get("status") or "unknown"),
            "updated_at": comp.get("updated_at"),
        }
        for comp in _require_records(data.get("components", []), "Statuspage components")
    ]

    incidents = []
    for inc in _require_records(data.get("incidents", []), "Statuspage incident collection"):
        if not _incident_is_active(inc):
            continue
        inc_status = str(inc.get("status") or "").lower()
        shortlink = _safe_http_url(inc.get("shortlink"))
        incidents.append(
            {
                "id": inc.get("id"),
                "name": inc.get("name"),
                "status": inc_status or "active",
                "impact": inc.get("impact"),
                "shortlink": shortlink,
                "started_at": inc.get("created_at"),
                "updated_at": inc.get("updated_at"),
                "url": shortlink or _safe_http_url(inc.get("url")),
            }
        )

    for comp in components:
        c_level = level_from_indicator(str(comp.get("status")))
        if c_level == "critical":
            overall_level = "critical"
        elif c_level == "warn" and overall_level in {"ok", "unknown"}:
            overall_level = "warn"

    for inc in incidents:
        impact = str(inc.get("impact") or "").lower()
        if impact in {"critical", "major", "major_outage", "service_disruption", "service_outage"}:
            overall_level = "critical"
        elif impact in {"minor", "degraded", "partial_outage"} and overall_level in {"ok", "unknown"}:
            overall_level = "warn"

    source_time = page.get("updated_at")
    reported = parse_datetime(source_time) is not None
    latest_inc = _latest_active_incident(incidents)
    latest_link = (latest_inc.get("url") or latest_inc.get("shortlink") or latest_inc.get("link")) if latest_inc else None

    return CheckResult(
        service=config.name,
        time=utciso(sample_time),
        overall_status=indicator,
        components=_unique_components(components),
        active_incidents=incidents,
        active_incident_count=len(incidents),
        raw_score=score_from_level(overall_level),
        confidence=0.98,
        updated_at=source_time if reported else utciso(sample_time),
        updated_at_from_source=reported,
        source_url=config.source_url,
        level=overall_level,
        latest_incident_link=latest_link,
    )


def parse_gemini_service(raw: bytes, config: ServiceConfig, sample_time: datetime) -> CheckResult:
    data = read_json(raw)
    if isinstance(data, dict):
        incidents = _require_records(data.get("incidents"), "Gemini incident collection")
        service_updated_at = data.get("updated_at")
        source = data["summary"] if isinstance(data.get("summary"), dict) else {}
    else:
        incidents = _require_records(data, "Gemini incident collection")
        service_updated_at = None
        source = {}

    relevant = []
    for incident in incidents:
        affected_products = incident.get("affected_products", [])
        products = []
        if isinstance(affected_products, list):
            products.extend(
                item.get("title", "")
                for item in affected_products
                if isinstance(item, dict) and isinstance(item.get("title"), str)
            )
        service_name = incident.get("service_name")
        if isinstance(service_name, str):
            products.append(service_name)

        is_target = any(
            "gemini" in str(product).lower() or "vertex gemini" in str(product).lower()
            for product in products
        )
        if not is_target:
            continue
        if not _incident_is_active(incident):
            continue

        severity = str(incident.get("severity") or "").lower()
        status_impact = str(incident.get("status_impact") or "").lower()
        derived_level = "warn"
        if status_impact in {"service_disruption", "service_outage"} or severity in {"high", "critical", "major"}:
            derived_level = "critical"

        uri = incident.get("uri")
        modified = incident.get("modified")
        relevant.append(
            {
                "id": uri or incident.get("id"),
                "name": incident.get("name") or incident.get("external_desc"),
                "status": status_impact or severity or "service_disruption",
                "impact": incident.get("severity") or incident.get("status_impact"),
                "product_scope": products,
                "link": _safe_http_url(uri, config.source_url),
                "started_at": incident.get("begin"),
                "updated_at": modified if parse_datetime(modified) else incident.get("begin"),
                "level": derived_level,
            }
        )

    if relevant:
        overall_level = "warn"
        for item in relevant:
            if item.get("level") == "critical":
                overall_level = "critical"
                break
    else:
        overall_level = "ok"
    latest_inc = _latest_active_incident(relevant) or {}
    latest_link = latest_inc.get("link")
    latest_dt = parse_datetime(latest_inc.get("updated_at"))

    components = []
    for incident in relevant:
        for product in incident.get("product_scope") or []:
            components.append({"name": str(product), "status": incident.get("level")})

    source_updated_at = source.get("updated_at")
    if parse_datetime(source_updated_at):
        updated_at = source_updated_at
        reported = True
    elif parse_datetime(service_updated_at):
        updated_at = service_updated_at
        reported = True
    elif latest_dt:
        updated_at = latest_dt.isoformat().replace("+00:00", "Z")
        reported = True
    else:
        updated_at = utciso(sample_time)
        reported = False

    return CheckResult(
        service=config.name,
        time=utciso(sample_time),
        overall_status="degraded_performance" if overall_level == "warn" else ("major_outage" if overall_level == "critical" else "operational"),
        components=_unique_components(components),
        active_incidents=relevant,
        active_incident_count=len(relevant),
        raw_score=score_from_level(overall_level),
        confidence=0.95,
        updated_at=updated_at,
        updated_at_from_source=reported,
        source_url=config.source_url,
        level=overall_level,
        latest_incident_link=latest_link,
    )


def _parse_rfc_datetime(text: str) -> Optional[datetime]:
    if not text:
        return None
    return parse_datetime(text)


def parse_json_like_field(text: str) -> Optional[str]:
    if not isinstance(text, str):
        return None

    patterns = [
        r"lastBuildDate\"?\s*[:=]\s*\"([^\"]+)\"",
        r"lastBuildDate:\s*\"([^\"]+)\"",
        r"lastBuildDate\s*=\s*'([^']+)'",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return None


# Stop incomplete tags at the next '<'. Once a script or style starts, consume
# through its closing tag or EOF so nested openers never rescan the same suffix.
_GROK_TAG = re.compile(r"<[^<>]+>")
_GROK_HIDDEN_BLOCK = re.compile(
    r"<(script|style)(?=[\s/>])[^<>]*>.*?(?:</\1\s*>|\Z)", re.IGNORECASE | re.DOTALL
)


def _parse_grok_feed(feed_raw: Optional[bytes]) -> tuple[List[Dict[str, Any]], Optional[datetime], bool]:
    if not feed_raw:
        return [], None, False

    feed_text = decode_text(feed_raw)
    if "\x00" in feed_text or re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", feed_text, re.IGNORECASE):
        return [], None, False
    try:
        root = ET.fromstring(feed_text)
    except ET.ParseError:
        return [], None, False

    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    channel = root.find("channel") if root.tag == "rss" else None
    if channel is None:
        return [], None, False

    channel_updated = _parse_rfc_datetime((channel.findtext("lastBuildDate") or "").strip())
    incidents = []
    for item in channel.findall("item"):
        title = (item.findtext("title") or "").strip()
        desc = html.unescape((item.findtext("description") or "").strip())
        link = _safe_http_url(item.findtext("link"))
        guid = (item.findtext("guid") or "").strip()[:1024] or None
        published = _parse_rfc_datetime((item.findtext("pubDate") or "").strip())
        desc_text = re.sub(r"\s+", " ", _GROK_TAG.sub(" ", desc)).strip()
        text = f"{title} {desc_text}".lower()
        categories = {
            (category.text or "").strip().lower()
            for category in item.findall("category")
            if category.text
        }

        is_resolved = (
            "resolved" in categories
            or "available" in categories
            or bool(re.search(r"\b(?:status\s*:\s*resolved|severity\s*:\s*available)\b", text))
        )
        if is_resolved:
            continue
        derived = _normalize_status_from_feed_text(text)
        if derived != "ok":
            incidents.append(
                {
                    "id": guid,
                    "name": title[:1024],
                    "status": derived,
                    "severity": derived,
                    "link": link,
                    "updated_at": published.isoformat().replace("+00:00", "Z") if published else None,
                    "raw_status": desc[:120],
                }
            )

    return incidents, channel_updated, True


def parse_grok_service(
    page_raw: Optional[bytes],
    feed_raw: Optional[bytes],
    config: ServiceConfig,
    sample_time: datetime,
) -> CheckResult:
    incidents, feed_updated, feed_ok = _parse_grok_feed(feed_raw)
    page_text = decode_text(page_raw or b"")

    if incidents:
        overall_level = "critical" if any(item.get("status") == "critical" for item in incidents) else "warn"
    elif feed_ok:
        overall_level = "ok"
    else:
        visible = _GROK_HIDDEN_BLOCK.sub(" ", page_text)
        visible = html.unescape(_GROK_TAG.sub(" ", visible))
        lowered = " ".join(visible.lower().split())
        if "all systems operational" in lowered or "all systems are operational" in lowered:
            overall_level = "ok"
        elif explicit := _grok_explicit_level(lowered):
            overall_level = explicit
        elif "degraded performance" in lowered:
            overall_level = "warn"
        else:
            # An unavailable or unrecognized source is not a provider outage.
            overall_level = "unknown"

    updated = feed_updated
    if not updated:
        updated = parse_datetime(parse_json_like_field(page_text))

    latest = _latest_active_incident(incidents)
    displayed = incidents[:30]
    if latest and latest not in displayed:
        displayed[-1] = latest
    overall_status = {
        "ok": "operational",
        "warn": "degraded_performance",
        "critical": "major_outage",
        "unknown": "error",
    }[overall_level]

    confidence = 0.9 if incidents else (0.85 if feed_ok else 0.45)
    if overall_level == "unknown":
        confidence = 0.3

    return CheckResult(
        service=config.name,
        time=utciso(sample_time),
        overall_status=overall_status,
        components=[{"name": "xAI System", "status": overall_level}],
        active_incidents=displayed,
        active_incident_count=len(incidents) if feed_ok else None,
        raw_score=score_from_level(overall_level),
        confidence=confidence,
        updated_at=utciso(updated or sample_time),
        updated_at_from_source=updated is not None,
        source_url=config.source_url,
        level=overall_level,
        error="No usable Grok RSS or status page signal" if overall_level == "unknown" else None,
        latest_incident_link=latest.get("link") if isinstance(latest, dict) else None,
    )


def _epoch_to_datetime(value: Any) -> Optional[datetime]:
    if value in (None, "") or isinstance(value, bool):
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


_AWS_AI_KEYWORDS = (
    "bedrock",
    "sagemaker",
    "amazon q",
    "codewhisperer",
    "comprehend",
    "rekognition",
    "polly",
    "transcribe",
    "translate",
    "textract",
    "lex",
    "kendra",
    "personalize",
    "forecast",
)
# Whole words only, so "lex" matches "Amazon Lex" but not "complex" or "flexible".
_AWS_AI_PATTERN = re.compile(
    r"\b(?:" + "|".join(re.escape(keyword) for keyword in _AWS_AI_KEYWORDS) + r")\b"
)


def _is_aws_ai_service(service_name: str, summary: str) -> bool:
    return bool(
        _AWS_AI_PATTERN.search(service_name.lower()) or _AWS_AI_PATTERN.search(summary.lower())
    )


def _aws_status_to_text(status: Any) -> str:
    status_str = "" if status is None else str(status)
    if status_str == "0":
        return "resolved"
    elif status_str == "1":
        return "investigating"
    elif status_str == "2":
        return "degraded"
    elif status_str == "3":
        return "critical"
    elif status_str == "4":
        return "monitoring"
    elif status_str == "5":
        return "resolved"
    else:
        return status_str or "active"


def parse_aws_service(raw: bytes, config: ServiceConfig, sample_time: datetime) -> CheckResult:
    data = read_json(raw)
    events = _require_records(data, "AWS incident collection")
    active_events = []
    stale_cutoff_days = 30

    for event in events:
        ended = event.get("end")
        if ended not in (None, "", 0, "0"):
            continue

        summary = str(event.get("summary") or "")
        region = event.get("region_name")
        service_name = str(event.get("service_name") or event.get("service") or "AWS Service")
        status_text = _aws_status_to_text(event.get("status"))
        if status_text.lower() == "resolved":
            continue
        logs = _coerce_list(event.get("event_log"))
        # Keep the first message if there is no dated log to order by.
        latest_log = logs[0] if logs else {}
        latest_log_date = None
        for log in logs:
            log_date = _epoch_to_datetime(log.get("timestamp"))
            if log_date is not None and (latest_log_date is None or log_date > latest_log_date):
                latest_log = log
                latest_log_date = log_date
        updated_at_dt = latest_log_date or _epoch_to_datetime(event.get("date"))

        if updated_at_dt and (sample_time - updated_at_dt).days > stale_cutoff_days:
            continue

        if not _is_aws_ai_service(service_name, summary):
            continue

        severity = "warn"
        if "critical" in status_text.lower():
            severity = "critical"
        if any(token in summary.lower() for token in ["outage", "disruption", "unavailable"]):
            severity = "critical"

        active_events.append(
            {
                "id": event.get("arn"),
                "name": f"{service_name} / {region}" if region else service_name,
                "status": status_text,
                "summary": summary,
                "updated_at": updated_at_dt.isoformat().replace("+00:00", "Z") if updated_at_dt else None,
                "link": None,
                "region": region,
                "severity": severity,
                "latest_message": latest_log.get("message"),
            }
        )

    overall_level = "ok"
    if any(evt.get("severity") == "critical" for evt in active_events):
        overall_level = "critical"
    elif active_events:
        overall_level = "warn"

    components = [
        {
            "name": evt.get("name"),
            "status": "major_outage" if evt["severity"] == "critical" else "degraded_performance",
            "region": evt.get("region"),
        }
        for evt in active_events[:25]
    ]

    updated_values = [parse_datetime(item.get("updated_at")) for item in active_events]
    updated_values = [v for v in updated_values if v]
    updated_at = max(updated_values) if updated_values else sample_time

    return CheckResult(
        service=config.name,
        time=utciso(sample_time),
        overall_status="operational" if overall_level == "ok" else ("degraded_performance" if overall_level == "warn" else "major_outage"),
        components=components,
        active_incidents=active_events[:25],
        active_incident_count=len(active_events),
        raw_score=score_from_level(overall_level),
        confidence=0.97,
        updated_at=utciso(updated_at),
        updated_at_from_source=bool(updated_values),
        source_url=config.source_url,
        level=overall_level,
        latest_incident_link=None,
    )


def collect_service(config: ServiceConfig) -> CheckResult:
    sample_time = utcnow()
    if config.kind == "statuspage":
        raw = fetch_with_retry(config.summary_url, timeout=config.timeout, retries=config.retries, accept_json=True)
        return parse_statuspage_service(raw, config, sample_time)
    if config.kind == "gemini":
        raw = fetch_with_retry(config.summary_url, timeout=config.timeout, retries=config.retries, accept_json=True)
        return parse_gemini_service(raw, config, sample_time)
    if config.kind == "grok":
        errors = []
        if config.feed_url:
            try:
                feed_raw = fetch_with_retry(config.feed_url, timeout=config.timeout, retries=config.retries)
            except Exception as exc:
                errors.append(f"RSS: {exc}")
            else:
                result = parse_grok_service(None, feed_raw, config, sample_time)
                if result.level != "unknown":
                    return result
        try:
            page_raw = fetch_with_retry(config.summary_url, timeout=config.timeout, retries=config.retries)
        except Exception as exc:
            errors.append(f"page: {exc}")
            page_raw = None
        result = parse_grok_service(page_raw, None, config, sample_time)
        if result.error and errors:
            result.error += " (" + "; ".join(errors) + ")"
        return result
    if config.kind == "aws":
        raw = fetch_with_retry(config.summary_url, timeout=config.timeout, retries=config.retries, accept_json=False)
        return parse_aws_service(raw, config, sample_time)
    raise ValueError(f"unknown service kind: {config.kind}")


class Store:
    def __init__(self, db_path: Path = DEFAULT_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        try:
            with self.transaction():
                self._migrate()
        except sqlite3.DatabaseError:
            self.conn.close()
            raise

    @contextmanager
    def transaction(self):
        if self.conn.in_transaction:
            yield
            return
        with self.conn:
            # Serialize writers before reading state, including across processes.
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def _migrate(self) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              ts INTEGER NOT NULL,
              service TEXT NOT NULL,
              level TEXT NOT NULL,
              score INTEGER NOT NULL,
              overall_status TEXT,
              confidence REAL NOT NULL,
              raw_score INTEGER NOT NULL,
              updated_at TEXT,
              source_url TEXT,
              payload TEXT NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS incidents (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              run_id INTEGER NOT NULL,
              service TEXT NOT NULL,
              payload TEXT NOT NULL,
              FOREIGN KEY(run_id) REFERENCES runs(id) ON DELETE CASCADE
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS service_state (
              service TEXT PRIMARY KEY,
              level TEXT NOT NULL,
              consec_bad INTEGER NOT NULL DEFAULT 0,
              consec_ok INTEGER NOT NULL DEFAULT 0,
              alert_active INTEGER NOT NULL DEFAULT 0,
              alert_level TEXT,
              first_bad_at INTEGER,
              updated_at INTEGER NOT NULL
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS alerts (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              ts INTEGER NOT NULL,
              service TEXT NOT NULL,
              type TEXT NOT NULL,
              level TEXT NOT NULL,
              message TEXT NOT NULL,
              run_id INTEGER
            )
            """
        )
        if "alert_level" not in {row["name"] for row in cur.execute("PRAGMA table_info(service_state)")}:
            cur.execute("ALTER TABLE service_state ADD COLUMN alert_level TEXT")
            cur.execute("""
                UPDATE service_state SET alert_level = COALESCE(
                    (SELECT CASE WHEN level IN ('warn', 'critical') THEN level END
                     FROM alerts WHERE service = service_state.service
                     ORDER BY id DESC LIMIT 1),
                    service_state.level
                ) WHERE alert_active = 1
            """)
        cur.execute("CREATE INDEX IF NOT EXISTS idx_runs_ts ON runs(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_incidents_run_id ON incidents(run_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts)")

    def get_state(self, service: str) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM service_state WHERE service = ?",
            (service,),
        ).fetchone()
        if row:
            return row
        return {
            "service": service,
            "level": "unknown",
            "consec_bad": 0,
            "consec_ok": 0,
            "alert_active": 0,
            "alert_level": None,
            "first_bad_at": None,
            "updated_at": int(time.time()),
        }

    def upsert_state(
        self,
        service: str,
        level: str,
        consec_bad: int,
        consec_ok: int,
        alert_active: int,
        first_bad_at: Optional[int],
        alert_level: Optional[str] = None,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO service_state (service, level, consec_bad, consec_ok, alert_active, first_bad_at, updated_at, alert_level)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(service) DO UPDATE SET
              level=excluded.level,
              consec_bad=excluded.consec_bad,
              consec_ok=excluded.consec_ok,
              alert_active=excluded.alert_active,
              alert_level=excluded.alert_level,
              first_bad_at=excluded.first_bad_at,
              updated_at=excluded.updated_at
            """,
            (service, level, consec_bad, consec_ok, alert_active, first_bad_at, int(time.time()), alert_level),
        )

    def save_run(self, result: CheckResult) -> int:
        with self.transaction():
            ts = int(datetime.fromisoformat(result.time.replace("Z", "+00:00")).timestamp())
            cur = self.conn.execute(
                """
                INSERT INTO runs(ts, service, level, score, overall_status, confidence, raw_score, updated_at, source_url, payload)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    ts,
                    result.service,
                    result.level,
                    result.raw_score,
                    result.overall_status,
                    result.confidence,
                    result.raw_score,
                    result.updated_at,
                    result.source_url,
                    json.dumps(result.to_payload(), ensure_ascii=False),
                ),
            )
            run_id = int(cur.lastrowid)
            for incident in result.active_incidents:
                self.conn.execute(
                    "INSERT INTO incidents(run_id, service, payload) VALUES (?, ?, ?)",
                    (run_id, result.service, json.dumps(incident, ensure_ascii=False)),
                )
        return run_id

    def save_alert(self, service: str, alert_type: str, level: str, message: str, run_id: int) -> None:
        self.conn.execute(
            "INSERT INTO alerts(ts, service, type, level, message, run_id) VALUES (?, ?, ?, ?, ?, ?)",
            (int(time.time()), service, alert_type, level, message, run_id),
        )

    def prune(self, retention_days: int = 30) -> None:
        cutoff = int((utcnow() - timedelta(days=retention_days)).timestamp())
        with self.transaction():
            self.conn.execute("DELETE FROM runs WHERE ts < ?", (cutoff,))
            self.conn.execute("DELETE FROM alerts WHERE ts < ?", (cutoff,))

    def close(self) -> None:
        self.conn.close()


def evaluate_transition(store: Store, result: CheckResult) -> List[Dict[str, Any]]:
    state = store.get_state(result.service)
    current_level = state["level"] or "unknown"
    consec_bad = int(state["consec_bad"])
    consec_ok = int(state["consec_ok"])
    alert_active = bool(state["alert_active"])
    alert_level = state["alert_level"]
    first_bad_at = state["first_bad_at"]

    alerts: List[Dict[str, Any]] = []
    observed = result.level
    now_ts = int(datetime.fromisoformat(result.time.replace("Z", "+00:00")).timestamp())

    if observed in {"warn", "critical"}:
        if current_level in {"ok", "unknown"}:
            consec_bad = 1
            if not alert_active or first_bad_at is None:
                first_bad_at = now_ts
        else:
            consec_bad += 1
        consec_ok = 0

        if not alert_active and consec_bad >= 2:
            alerts.append(
                {
                    "type": "alert",
                    "service": result.service,
                    "level": observed,
                    "message": f"{result.service} is in {observed.upper()} state (sampled {result.time})",
                }
            )
            alert_active = True
            alert_level = observed
        elif alert_active and alert_level != "critical" and observed == "critical":
            alert_level = observed
            alerts.append(
                {
                    "type": "escalate",
                    "service": result.service,
                    "level": "critical",
                    "message": f"{result.service} escalated to CRITICAL",
                }
            )
    elif observed == "ok":
        consec_ok += 1
        if alert_active and consec_ok >= 2:
            alerts.append(
                {
                    "type": "recover",
                    "service": result.service,
                    "level": "ok",
                    "message": f"{result.service} recovered",
                }
            )
            alert_active = False
            alert_level = None
        if not alert_active:
            first_bad_at = None
        consec_bad = 0
    else:
        # Source failures are monitor health problems, not provider incidents.
        # Keep the existing alert latch untouched and do not count UNKNOWN as a
        # service degradation sample.
        consec_ok = 0

    result.level = observed
    result.consecutive_anomalies = consec_bad if observed in {"warn", "critical"} else 0
    result.consecutive_recoveries = consec_ok if observed == "ok" else 0
    result.first_anomaly_at = utciso(utcfromtimestamp(first_bad_at)) if first_bad_at is not None else None
    result.anomaly_seconds = None
    if first_bad_at is not None and observed in {"warn", "critical"}:
        result.anomaly_seconds = max(0, now_ts - int(first_bad_at))

    store.upsert_state(result.service, observed, consec_bad, consec_ok, int(alert_active), first_bad_at, alert_level)
    return alerts


@contextmanager
def _atomic_output(path: Path):
    # Exclusive creation honors the process umask for new files. Keep existing
    # permissions when replacing an output on the same filesystem.
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    stream = temporary.open("xb")
    try:
        with stream:
            with suppress(FileNotFoundError):
                temporary.chmod(path.stat().st_mode & 0o777)
            yield stream
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _atomic_write_text(path: Path, content: str) -> None:
    with _atomic_output(path) as stream:
        stream.write(content.encode("utf-8"))


def write_last_run(output_dir: Path, results: List[CheckResult], alerts: List[Dict[str, Any]]) -> Dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": utciso(),
        "services": [result.to_payload() for result in results],
        "alerts": alerts,
    }
    _atomic_write_text(output_dir / "last_run.json", json.dumps(payload, ensure_ascii=False, indent=2))
    return payload


MAX_EVENT_BYTES = 25_000_000


def append_events_ndjson(output_dir: Path, results: List[CheckResult], alerts: List[Dict[str, Any]], run_id_map: Dict[str, int]) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "events.ndjson"
    cutoff = utcnow() - timedelta(days=30)
    lines = deque()
    size = 0

    def retain(row, line):
        nonlocal size
        stamp = parse_datetime(row.get("time") or row.get("ts"))
        if stamp is None or stamp < cutoff or len(line) > MAX_EVENT_BYTES:
            return
        lines.append(line)
        size += len(line)
        while size > MAX_EVENT_BYTES:
            size -= len(lines.popleft())

    if path.exists():
        with path.open("rb") as stream:
            # Only the last complete records can fit, even for a legacy oversized log.
            if stream.seek(0, os.SEEK_END) > MAX_EVENT_BYTES:
                stream.seek(-MAX_EVENT_BYTES - 1, os.SEEK_END)
                stream.readline()
            else:
                stream.seek(0)
            for line in stream:
                try:
                    row = json.loads(line.decode("utf-8"))
                except (ValueError, RecursionError):
                    continue
                if isinstance(row, dict):
                    retain(row, line.rstrip(b"\r\n") + b"\n")

    for result in results:
        row = result.to_payload()
        row.update(type="sample", run_id=run_id_map.get(result.service))
        retain(row, (json.dumps(row, ensure_ascii=False) + "\n").encode())
    for alert in alerts:
        row = {
            "type": "alert", "ts": utciso(), "service": alert["service"],
            "level": alert["level"], "kind": alert["type"], "message": alert["message"],
        }
        retain(row, (json.dumps(row, ensure_ascii=False) + "\n").encode())
    with _atomic_output(path) as stream:
        stream.writelines(lines)


def _markdown_text(value: Any, *, table: bool = False) -> str:
    text = html.escape(" ".join(str(value or "").split()), quote=False)
    text = re.sub(r"([\\`*_\[\]~])", r"\\\1", text)
    return text.replace("|", r"\|") if table else text


def generate_daily_report(store: Store, report_dir: Path, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = _as_utc(now or utcnow())
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    report_dir.mkdir(parents=True, exist_ok=True)
    until = int(now.timestamp())
    since = until - 86400
    rows = store.conn.execute(
        "SELECT service, ts, level FROM runs WHERE ts >= ? AND ts <= ? ORDER BY ts, id",
        (since, until),
    ).fetchall()
    incidents = store.conn.execute(
        """
        SELECT incidents.service, incidents.payload, runs.ts
        FROM runs JOIN incidents ON incidents.run_id = runs.id
        WHERE runs.ts >= ? AND runs.ts <= ?
        ORDER BY runs.ts DESC, runs.id DESC, incidents.id DESC
        """,
        (since, until),
    )

    by_service: Dict[str, List[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        by_service[row["service"]].append(row)

    recent_incidents: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    seen = defaultdict(set)
    for item in incidents:
        service = item["service"]
        if len(recent_incidents[service]) >= 30:
            continue
        try:
            payload = json.loads(item["payload"])
        except (ValueError, TypeError):
            continue
        if not isinstance(payload, dict):
            continue
        # Keep the newest sample for each provider incident. Without an ID,
        # only collapse identical records.
        key = str(payload["id"]) if payload.get("id") else item["payload"]
        if key in seen[service]:
            continue
        seen[service].add(key)
        recent_incidents[service].append(
            {
                "time": utcfromtimestamp(int(item["ts"])).isoformat().replace("+00:00", "Z"),
                "name": _incident_name(payload),
                "status": payload.get("status"),
                "link": _safe_http_url(payload.get("link") or payload.get("url")),
            }
        )

    summary: Dict[str, Any] = {
        "generated_at": utciso(now),
        "window": {
            "start": utcfromtimestamp(since).isoformat().replace("+00:00", "Z"),
            "end": utcfromtimestamp(until).isoformat().replace("+00:00", "Z"),
        },
        "services": {},
    }

    for service, entries in by_service.items():
        total = len(entries)
        level_counts = Counter(entry["level"] for entry in entries)
        ok_count = level_counts.get("ok", 0)
        warn_count = level_counts.get("warn", 0)
        critical_count = level_counts.get("critical", 0)
        unknown_count = level_counts.get("unknown", 0)
        measured_total = ok_count + warn_count + critical_count
        latest = entries[-1]
        recent = recent_incidents.get(service, [])
        summary["services"][service] = {
            "total_checks_24h": total,
            "measured_checks_24h": measured_total,
            "ok": ok_count,
            "warn": warn_count,
            "critical": critical_count,
            "unknown": unknown_count,
            "sla": round((ok_count / measured_total) * 100, 2) if measured_total else None,
            "latest_status": latest["level"],
            "latest_at": utcfromtimestamp(int(latest["ts"])).isoformat().replace("+00:00", "Z"),
            "recent_incidents": recent[:30],
        }

    json_path = report_dir / f"daily-report-{start.strftime('%Y-%m-%d')}.json"
    _atomic_write_text(json_path, json.dumps(summary, ensure_ascii=False, indent=2))

    md_lines = [
        f"# Daily status report {start.strftime('%Y-%m-%d')}",
        "",
        f"Window (UTC): {summary['window']['start']} to {summary['window']['end']}",
        "",
        "| Service | SLA(OK%) | OK | WARN | CRITICAL | UNKNOWN | Latest |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for service, item in sorted(summary["services"].items(), key=lambda entry: entry[0]):
        sla_text = f"{item['sla']:.2f}" if item["sla"] is not None else "n/a"
        service_cell = _markdown_text(service, table=True)
        md_lines.append(
            f"| {service_cell} | {sla_text} | {item['ok']} | {item['warn']} | "
            f"{item['critical']} | {item['unknown']} | {_markdown_text(item['latest_status'], table=True)} |"
        )
    md_lines.append("")
    md_lines.append("## 各服务最近 30 条事件")
    for service, item in sorted(summary["services"].items(), key=lambda entry: entry[0]):
        md_lines.append(f"### {_markdown_text(service)}")
        service_incidents = item["recent_incidents"]
        if not service_incidents:
            md_lines.append("- 无事件记录")
            continue
        for inc in service_incidents:
            md_lines.append(f"- {inc['time']} | {_markdown_text(inc.get('status'))} | {_markdown_text(inc.get('name'))}")
        md_lines.append("")

    md_path = report_dir / f"daily-report-{start.strftime('%Y-%m-%d')}.md"
    _atomic_write_text(md_path, "\n".join(md_lines))

    return summary


def _safe_level(level: Any) -> str:
    value = str(level or "unknown").strip().lower()
    return value if value in {"ok", "warn", "critical", "unknown"} else "unknown"


def _level_rank(level: str) -> int:
    return {"ok": 0, "unknown": 1, "warn": 2, "critical": 3}.get(_safe_level(level), 1)


def _format_seconds(seconds: Any, lang: str = "zh") -> str:
    try:
        total = int(seconds)
    except Exception:
        return "-"
    if total < 60:
        return f"{total}s" if lang == "en" else f"{total} 秒"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} min" if lang == "en" else f"{minutes} 分钟"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h {minutes % 60}m" if lang == "en" else f"{hours} 小时 {minutes % 60} 分钟"
    return f"{hours // 24}d {hours % 24}h" if lang == "en" else f"{hours // 24} 天 {hours % 24} 小时"


def _display_time(value: Any, lang: str = "zh") -> str:
    dt = parse_datetime(value)
    if not dt:
        return str(value or "-")
    try:
        beijing = dt.astimezone(timezone(timedelta(hours=8)))
    except OverflowError:
        return "-"
    label = "Beijing" if lang == "en" else "北京时间"
    return f"{beijing:%Y-%m-%d %H:%M:%S} {label} / {dt:%Y-%m-%d %H:%M:%S} UTC"


def _next_schedule_time(value: Any, lang: str = "zh") -> str:
    dt = parse_datetime(value)
    if not dt:
        return "-"
    base = dt.replace(second=0, microsecond=0)
    next_minute = ((base.minute // 5) + 1) * 5
    if next_minute >= 60:
        try:
            next_dt = base.replace(minute=0) + timedelta(hours=1)
        except OverflowError:
            return "-"
    else:
        next_dt = base.replace(minute=next_minute)
    return _display_time(next_dt.isoformat().replace("+00:00", "Z"), lang)


def _level_label(level: str) -> str:
    return {
        "ok": "正常",
        "warn": "预警",
        "critical": "严重",
        "unknown": "未知",
    }.get(_safe_level(level), "未知")


def _html_link(url: Optional[str], label: str) -> str:
    url = _safe_http_url(url)
    if not url:
        return ""
    safe_url = html.escape(str(url), quote=True)
    return f"<a href=\"{safe_url}\" rel=\"noreferrer\" target=\"_blank\">{html.escape(label)}</a>"


def _i18n_attrs(en: str, zh: str) -> str:
    return f"data-i18n-en=\"{html.escape(en, quote=True)}\" data-i18n-zh=\"{html.escape(zh, quote=True)}\""


def _i18n_text(en: str, zh: str) -> str:
    return f"<span {_i18n_attrs(en, zh)}>{html.escape(en)}</span>"


def _html_link_i18n(url: Optional[str], en: str, zh: str) -> str:
    url = _safe_http_url(url)
    if not url:
        return ""
    safe_url = html.escape(str(url), quote=True)
    return f"<a href=\"{safe_url}\" rel=\"noreferrer\" target=\"_blank\" {_i18n_attrs(en, zh)}>{html.escape(en)}</a>"


def _incident_name(incident: Dict[str, Any]) -> str:
    return str(
        incident.get("name")
        or incident.get("summary")
        or incident.get("message")
        or incident.get("id")
        or "事件"
    )


def _public_asset_payloads(generated_at: str, worst_level: str) -> Dict[str, str]:
    safe_generated = html.escape(generated_at or utciso())
    level = _safe_level(worst_level)
    level_text = _level_label(level)
    level_color = {
        "ok": "#137333",
        "warn": "#b06000",
        "critical": "#b3261e",
        "unknown": "#5f6368",
    }[level]
    robots = f"""User-agent: *
Allow: /

Sitemap: {SITE_URL}sitemap.xml
"""
    sitemap = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>{SITE_URL}</loc>
    <lastmod>{safe_generated}</lastmod>
    <changefreq>always</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>{SITE_URL}last_run.json</loc>
    <lastmod>{safe_generated}</lastmod>
    <changefreq>always</changefreq>
    <priority>0.8</priority>
  </url>
</urlset>
"""
    favicon = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="14" fill="#0b57d0"/>
  <circle cx="48" cy="16" r="7" fill="{level_color}"/>
  <text x="12" y="42" font-family="Arial, sans-serif" font-size="28" font-weight="800" fill="#fff">AI</text>
</svg>
"""
    status_svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="420" height="120" viewBox="0 0 420 120" role="img" aria-label="AI Status Hub {level.upper()}">
  <rect width="420" height="120" rx="14" fill="#ffffff" stroke="#d9dee7"/>
  <circle cx="48" cy="60" r="16" fill="{level_color}"/>
  <text x="82" y="52" font-family="Arial, sans-serif" font-size="22" font-weight="800" fill="#18212f">AI Status Hub</text>
  <text x="82" y="82" font-family="Arial, sans-serif" font-size="20" fill="{level_color}">{level_text} / {level.upper()}</text>
</svg>
"""
    og_svg = """<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630" viewBox="0 0 1200 630" role="img" aria-label="AI Status Hub official status dashboard">
  <rect width="1200" height="630" fill="#f6f7f9"/>
  <rect x="70" y="62" width="1060" height="506" rx="18" fill="#ffffff" stroke="#d9dee7"/>
  <text x="110" y="128" font-family="Arial, sans-serif" font-size="48" font-weight="800" fill="#18212f">AI Status Hub</text>
  <text x="110" y="174" font-family="Arial, sans-serif" font-size="23" fill="#657083">Official-source AI provider outage/status dashboard</text>
  <text x="110" y="210" font-family="Arial, sans-serif" font-size="21" fill="#657083">OpenAI, Claude, Gemini, Grok, and AWS</text>
  <rect x="110" y="250" width="230" height="112" rx="10" fill="#fce8e6" stroke="#f4b7b1"/>
  <text x="132" y="295" font-family="Arial, sans-serif" font-size="25" font-weight="800" fill="#b3261e">CRITICAL</text>
  <text x="132" y="330" font-family="Arial, sans-serif" font-size="20" fill="#5f1b17">Major incidents</text>
  <rect x="370" y="250" width="230" height="112" rx="10" fill="#fff3dc" stroke="#f0c36d"/>
  <text x="392" y="295" font-family="Arial, sans-serif" font-size="25" font-weight="800" fill="#b06000">WARN</text>
  <text x="392" y="330" font-family="Arial, sans-serif" font-size="20" fill="#6f4600">Degradation</text>
  <rect x="630" y="250" width="230" height="112" rx="10" fill="#e7f4ea" stroke="#9fd1aa"/>
  <text x="652" y="295" font-family="Arial, sans-serif" font-size="25" font-weight="800" fill="#137333">OK</text>
  <text x="652" y="330" font-family="Arial, sans-serif" font-size="20" fill="#194d2b">Operational</text>
  <rect x="890" y="250" width="180" height="112" rx="10" fill="#eceff3" stroke="#c9d1dc"/>
  <text x="912" y="295" font-family="Arial, sans-serif" font-size="25" font-weight="800" fill="#5f6368">JSON</text>
  <text x="912" y="330" font-family="Arial, sans-serif" font-size="20" fill="#4d5562">API</text>
  <text x="110" y="410" font-family="Arial, sans-serif" font-size="25" font-weight="800" fill="#18212f">No API keys. GitHub Actions + Pages. Fork and self-host.</text>
  <text x="110" y="458" font-family="Arial, sans-serif" font-size="21" fill="#657083">Static dashboard, JSON snapshots, NDJSON events, daily reports.</text>
  <text x="110" y="515" font-family="Arial, sans-serif" font-size="22" fill="#0b57d0">github.com/study8677/ai-status-hub</text>
</svg>
"""
    return {
        "robots.txt": robots,
        "sitemap.xml": sitemap,
        "favicon.svg": favicon,
        "status.svg": status_svg,
        "og.svg": og_svg,
    }


def write_public_assets(public_dir: Path, generated_at: str, worst_level: str) -> None:
    for name, payload in _public_asset_payloads(generated_at, worst_level).items():
        _atomic_write_text(public_dir / name, payload)
    schema_source = ROOT_DIR / "docs" / "schema"
    if schema_source.exists():
        schema_target = public_dir / "schema"
        schema_target.mkdir(parents=True, exist_ok=True)
        for schema_file in schema_source.glob("*.json"):
            _atomic_write_text(schema_target / schema_file.name, schema_file.read_text(encoding="utf-8"))


def _number(value: Any) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else 0
    except (TypeError, ValueError, OverflowError):
        return 0


def render_public_page(last_run_path: Path, public_dir: Path) -> None:
    if not last_run_path.exists():
        return
    with open(last_run_path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    if not isinstance(data, dict):
        raise ValueError("snapshot must be an object")
    services = sorted(
        _coerce_list(data.get("services")),
        key=lambda item: (-_level_rank(str(item.get("level"))), str(item.get("service", ""))),
    )
    level_counts = Counter(_safe_level(item.get("level")) for item in services)
    worst_level = services[0].get("level", "unknown") if services else "unknown"
    worst_level = _safe_level(worst_level)
    generated_at_raw = str(data.get("generated_at", ""))
    generated_at_en = _display_time(generated_at_raw, "en")
    generated_at_zh = _display_time(generated_at_raw, "zh")
    next_schedule_at_en = _next_schedule_time(generated_at_raw, "en")
    next_schedule_at_zh = _next_schedule_time(generated_at_raw, "zh")
    repo_url = "https://github.com/study8677/ai-status-hub"
    actions_url = "https://github.com/study8677/ai-status-hub/actions/workflows/monitor.yml"
    site_url = SITE_URL
    api_url = f"{SITE_URL}last_run.json"
    docs_url = "https://github.com/study8677/ai-status-hub/blob/main/docs/SELF_HOST.md"
    og_url = f"{SITE_URL}og.svg"
    favicon_url = f"{SITE_URL}favicon.svg"
    title_by_level = {
        "ok": ("All monitored providers are operational", "所有监控服务均为正常"),
        "warn": ("Some monitored providers report degraded service", "部分监控服务出现降级或预警"),
        "critical": ("At least one monitored provider reports a major incident", "至少一个监控服务处于严重异常"),
        "unknown": ("Some official source data is incomplete", "监控源数据不完整"),
    }

    cards = []
    incident_rows = []
    for item in services:
        level = _safe_level(item.get("level"))
        service = html.escape(str(item.get("service", "")))
        score = int(_number(item.get("raw_score")))
        status = html.escape(str(item.get("overall_status", "")))
        source_url = str(item.get("source_url") or "")
        incident_link = str(item.get("latest_incident_link") or "")
        source_error = str(item.get("error") or "")
        incidents = _coerce_list(item.get("active_incidents"))
        components = _coerce_list(item.get("components"))
        latest_incident = _latest_active_incident(incidents) or {}
        if latest_incident:
            incident_label_en = _incident_name(latest_incident)
            incident_label_zh = incident_label_en
            incident_link = str(latest_incident.get("url") or latest_incident.get("shortlink") or latest_incident.get("link") or "")
        elif source_error:
            incident_label_en = f"Official source error: {source_error}"
            incident_label_zh = f"官方源错误：{source_error}"
        else:
            incident_label_en = "No active incident reported"
            incident_label_zh = "暂无进行中事件"
        active_count = item.get("active_incident_count")
        count_is_lower_bound = False
        if type(active_count) is not int or active_count < len(incidents):
            active_count = len(incidents)
            # Old snapshots do not retain the parser kind. A list of exactly
            # 25 or 30 incidents may have been capped, even for custom names.
            count_is_lower_bound = active_count in (25, 30)
        active_count_text = f"≥{active_count}" if count_is_lower_bound else str(active_count)
        active_label_en = "Active (at least)" if count_is_lower_bound else "Active"
        active_label_zh = "进行中（至少）" if count_is_lower_bound else "进行中"
        duration_en = _format_seconds(item.get("anomaly_seconds"), "en")
        duration_zh = _format_seconds(item.get("anomaly_seconds"), "zh")
        confidence = f"{_number(item.get('confidence')):.2f}"
        if item.get("updated_at_from_source") is False:
            updated_at_en, updated_at_zh = "Unavailable", "暂无数据"
        else:
            updated_at_en = _display_time(item.get("updated_at"), "en")
            updated_at_zh = _display_time(item.get("updated_at"), "zh")
        sampled_at_en = _display_time(item.get("time"), "en")
        sampled_at_zh = _display_time(item.get("time"), "zh")

        if item.get("service") == "Gemini":
            # Collapse the displayed products without changing the snapshot or
            # the first-seen display order.
            by_name: Dict[str, Dict[str, Any]] = {}
            for component in components:
                name = str(component.get("name", "Component"))
                previous = by_name.get(name)
                if previous is None or (
                    _level_rank(str(component.get("status"))) > _level_rank(str(previous.get("status")))
                ):
                    by_name[name] = component
            components = list(by_name.values())

        impacted_components = []
        healthy_components = []
        for component in components:
            component_status = str(component.get("status", "unknown"))
            component_label = f"{str(component.get('name', 'Component'))} {component_status}"
            if level_from_indicator(component_status) != "ok":
                impacted_components.append(component_label)
            elif level in {"warn", "critical"}:
                healthy_components.append(component_label)
        impacted_components.extend(healthy_components)
        component_text_en = ", ".join(impacted_components[:4]) if impacted_components else "No affected component reported"
        component_text_zh = ", ".join(impacted_components[:4]) if impacted_components else "官方源未报告受影响组件"
        if len(impacted_components) > 4:
            component_text_en += f", plus {len(impacted_components) - 4} more"
            component_text_zh += f"，另外 {len(impacted_components) - 4} 项"

        links = " ".join(
            part
            for part in [
                _html_link_i18n(source_url, "Official source", "官方源"),
                _html_link_i18n(incident_link, "Incident link", "事件链接"),
            ]
            if part
        )
        badge_text_en = level.upper()
        badge_text_zh = f"{_level_label(level)} {level.upper()}"

        cards.append(
            f"""
            <article class="service-card {level}">
              <div class="service-topline">
                <h2>{service}</h2>
                <span class="badge {level}" {_i18n_attrs(badge_text_en, badge_text_zh)}>{badge_text_en}</span>
              </div>
              <div class="score-row">
                <strong>{score}</strong>
                {_i18n_text("Score", "分数")}
                <strong>{active_count_text}</strong>
                {_i18n_text(active_label_en, active_label_zh)}
                <strong {_i18n_attrs(duration_en, duration_zh)}>{duration_en}</strong>
                {_i18n_text("Duration", "持续")}
              </div>
              <dl>
                <div><dt {_i18n_attrs("Status", "状态")}>Status</dt><dd>{status}</dd></div>
                <div><dt {_i18n_attrs("Incident", "事件")}>Incident</dt><dd {_i18n_attrs(incident_label_en, incident_label_zh)}>{html.escape(incident_label_en)}</dd></div>
                <div><dt {_i18n_attrs("Components", "组件")}>Components</dt><dd {_i18n_attrs(component_text_en, component_text_zh)}>{html.escape(component_text_en)}</dd></div>
                <div><dt {_i18n_attrs("Source updated", "源更新时间")}>Source updated</dt><dd {_i18n_attrs(updated_at_en, updated_at_zh)}>{html.escape(updated_at_en)}</dd></div>
                <div><dt {_i18n_attrs("Sampled", "采样时间")}>Sampled</dt><dd {_i18n_attrs(sampled_at_en, sampled_at_zh)}>{html.escape(sampled_at_en)}</dd></div>
                <div><dt {_i18n_attrs("Confidence", "置信度")}>Confidence</dt><dd>{confidence}</dd></div>
              </dl>
              <div class="links">{links}</div>
            </article>
            """
        )
        for incident in incidents[:5]:
            incident_rows.append(
                f"""
                <tr>
                  <td>{service}</td>
                  <td><span class="badge {level}" {_i18n_attrs(badge_text_en, badge_text_zh)}>{badge_text_en}</span></td>
                  <td>{html.escape(_incident_name(incident))}</td>
                  <td>{html.escape(str(incident.get('status') or incident.get('severity') or 'active'))}</td>
                  <td>{_html_link_i18n(str(incident.get('link') or incident.get('url') or ''), 'Open', '打开')}</td>
                </tr>
                """
            )

    status_title_en, status_title_zh = title_by_level.get(worst_level, title_by_level["unknown"])

    html_body = f"""<!doctype html>
<html lang="en">
  <head>
    <meta charset='utf-8' />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>AI Status Hub - Official AI Provider Status Monitor</title>
    <meta name="description" content="Official-source AI provider outage/status dashboard for OpenAI, Claude, Gemini, Grok, and AWS. No API keys, GitHub Actions + Pages, JSON API." />
    <link rel="canonical" href="{html.escape(site_url, quote=True)}" />
    <link rel="icon" href="{html.escape(favicon_url, quote=True)}" type="image/svg+xml" />
    <meta property="og:title" content="AI Status Hub" />
    <meta property="og:description" content="Official-source AI outage/status dashboard for OpenAI, Claude, Gemini, Grok, and AWS. No API keys. Runs on GitHub Actions + Pages." />
    <meta property="og:type" content="website" />
    <meta property="og:url" content="{html.escape(site_url, quote=True)}" />
    <meta property="og:image" content="{html.escape(og_url, quote=True)}" />
    <meta name="twitter:card" content="summary_large_image" />
    <meta name="twitter:title" content="AI Status Hub" />
    <meta name="twitter:description" content="Official-source AI outage/status dashboard with JSON API and GitHub Pages hosting." />
    <meta name="twitter:image" content="{html.escape(og_url, quote=True)}" />
    <meta name="theme-color" content="#0b57d0" />
    <style>
      :root {{
        color-scheme: light;
        --bg: #f6f7f9;
        --panel: #ffffff;
        --text: #18212f;
        --muted: #657083;
        --line: #d9dee7;
        --ok: #137333;
        --warn: #b06000;
        --critical: #b3261e;
        --unknown: #5f6368;
      }}
      * {{ box-sizing: border-box; }}
      body {{
        margin: 0;
        background: var(--bg);
        color: var(--text);
        font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      }}
      header {{
        background: #ffffff;
        border-bottom: 1px solid var(--line);
      }}
      .wrap {{
        width: min(1180px, calc(100% - 32px));
        margin: 0 auto;
      }}
      .hero {{
        display: grid;
        grid-template-columns: 1fr auto;
        gap: 24px;
        align-items: end;
        padding: 28px 0 22px;
      }}
      h1 {{
        margin: 0 0 8px;
        font-size: 28px;
        line-height: 1.15;
        letter-spacing: 0;
      }}
      .subtitle, .meta, dd, td {{
        color: var(--muted);
      }}
      .subtitle, .meta {{
        margin: 0;
        font-size: 14px;
      }}
      .summary {{
        display: flex;
        gap: 8px;
        justify-content: flex-end;
        flex-wrap: wrap;
      }}
      .hero-side {{
        display: grid;
        justify-items: end;
        gap: 10px;
      }}
      .header-actions {{
        display: flex;
        gap: 12px;
        flex-wrap: wrap;
        justify-content: flex-end;
      }}
      .header-actions a {{
        color: #0b57d0;
        font-size: 14px;
        font-weight: 700;
      }}
      .lang-switch {{
        display: inline-flex;
        gap: 4px;
        padding: 3px;
        border: 1px solid var(--line);
        border-radius: 8px;
        background: #f6f7f9;
      }}
      .lang-switch button {{
        min-height: 28px;
        border: 0;
        border-radius: 6px;
        background: transparent;
        color: var(--muted);
        cursor: pointer;
        font: inherit;
        font-size: 13px;
        font-weight: 800;
        padding: 3px 9px;
      }}
      .lang-switch button[aria-pressed="true"] {{
        background: #ffffff;
        color: #0b57d0;
        box-shadow: 0 1px 2px rgba(24, 33, 47, 0.12);
      }}
      .cta-row {{
        display: flex;
        gap: 10px;
        flex-wrap: wrap;
        margin-top: 14px;
      }}
      .cta {{
        display: inline-flex;
        align-items: center;
        min-height: 34px;
        border-radius: 8px;
        border: 1px solid var(--line);
        background: #ffffff;
        padding: 6px 11px;
        color: #0b57d0;
        font-size: 14px;
        font-weight: 800;
        text-decoration: none;
      }}
      .cta.primary {{
        background: #0b57d0;
        border-color: #0b57d0;
        color: #ffffff;
      }}
      .badge {{
        display: inline-flex;
        align-items: center;
        min-height: 24px;
        border-radius: 999px;
        padding: 3px 9px;
        font-size: 12px;
        font-weight: 800;
        letter-spacing: 0;
      }}
      .badge.ok {{ color: var(--ok); background: #e7f4ea; }}
      .badge.warn {{ color: var(--warn); background: #fff3dc; }}
      .badge.critical {{ color: var(--critical); background: #fce8e6; }}
      .badge.unknown {{ color: var(--unknown); background: #eceff3; }}
      main {{
        padding: 24px 0 42px;
      }}
      .status-banner {{
        border: 1px solid var(--line);
        border-left-width: 6px;
        background: var(--panel);
        padding: 16px 18px;
        margin-bottom: 18px;
      }}
      .status-banner.ok {{ border-left-color: var(--ok); }}
      .status-banner.warn {{ border-left-color: var(--warn); }}
      .status-banner.critical {{ border-left-color: var(--critical); }}
      .status-banner.unknown {{ border-left-color: var(--unknown); }}
      .status-banner strong {{
        display: block;
        font-size: 18px;
        margin-bottom: 4px;
      }}
      .update-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
        gap: 10px;
        margin: 0 0 18px;
      }}
      .update-item {{
        background: var(--panel);
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 12px 14px;
      }}
      .update-item strong {{
        display: block;
        font-size: 13px;
        margin-bottom: 4px;
      }}
      .value-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
        gap: 12px;
        margin: 0 0 20px;
      }}
      .value-card {{
        background: var(--panel);
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 14px;
      }}
      .value-card strong {{
        display: block;
        margin-bottom: 6px;
      }}
      .value-card p {{
        margin: 0;
        color: var(--muted);
        line-height: 1.55;
      }}
      .grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(290px, 1fr));
        gap: 14px;
      }}
      .service-card {{
        background: var(--panel);
        border: 1px solid var(--line);
        border-top: 5px solid var(--unknown);
        border-radius: 8px;
        padding: 16px;
      }}
      .service-card.ok {{ border-top-color: var(--ok); }}
      .service-card.warn {{ border-top-color: var(--warn); }}
      .service-card.critical {{ border-top-color: var(--critical); }}
      .service-topline {{
        display: flex;
        justify-content: space-between;
        gap: 12px;
        align-items: center;
      }}
      h2 {{
        margin: 0;
        font-size: 18px;
        line-height: 1.25;
        letter-spacing: 0;
      }}
      .score-row {{
        display: grid;
        grid-template-columns: auto 1fr auto 1fr auto 1fr;
        gap: 4px 8px;
        align-items: baseline;
        margin: 14px 0;
        border-top: 1px solid var(--line);
        border-bottom: 1px solid var(--line);
        padding: 12px 0;
      }}
      .score-row strong {{
        font-size: 20px;
      }}
      .score-row span {{
        color: var(--muted);
        font-size: 12px;
      }}
      dl {{
        margin: 0;
        display: grid;
        gap: 8px;
      }}
      dl div {{
        display: grid;
        grid-template-columns: 96px 1fr;
        gap: 10px;
      }}
      dt {{
        color: #3c4656;
        font-size: 12px;
        font-weight: 800;
      }}
      dd {{
        margin: 0;
        overflow-wrap: anywhere;
      }}
      .links {{
        min-height: 24px;
        margin-top: 14px;
        display: flex;
        gap: 12px;
        flex-wrap: wrap;
      }}
      a {{
        color: #0b57d0;
        text-decoration-thickness: 1px;
        text-underline-offset: 3px;
      }}
      section {{
        margin-top: 24px;
      }}
      .section-head {{
        display: flex;
        justify-content: space-between;
        gap: 12px;
        align-items: baseline;
        flex-wrap: wrap;
        margin-bottom: 10px;
      }}
      .section-head h2 {{
        margin: 0;
      }}
      .endpoint-grid {{
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
        gap: 12px;
      }}
      .endpoint {{
        background: var(--panel);
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 14px;
      }}
      code {{
        display: block;
        margin-top: 8px;
        padding: 8px;
        border-radius: 6px;
        background: #f0f3f7;
        color: #263244;
        overflow-wrap: anywhere;
      }}
      table {{
        width: 100%;
        border-collapse: collapse;
        background: var(--panel);
        border: 1px solid var(--line);
      }}
      th, td {{
        text-align: left;
        padding: 10px 12px;
        border-bottom: 1px solid var(--line);
        vertical-align: top;
        font-size: 14px;
      }}
      th {{
        color: #3c4656;
        font-size: 12px;
        text-transform: uppercase;
      }}
      @media (max-width: 760px) {{
        .hero {{
          grid-template-columns: 1fr;
          align-items: start;
        }}
        .summary {{
          justify-content: flex-start;
        }}
        .hero-side {{
          justify-items: start;
        }}
        .header-actions {{
          justify-content: flex-start;
        }}
        table {{
          display: block;
          overflow-x: auto;
        }}
      }}
    </style>
  </head>
  <body>
    <header>
      <div class="wrap hero">
        <div>
          <h1>AI Status Hub</h1>
          <p class="subtitle" {_i18n_attrs("Official-source AI provider outage/status dashboard for OpenAI, Claude, Gemini, Grok, and AWS.", "AI 服务官方状态中心，聚合 OpenAI、Claude、Gemini、Grok、AWS 官方状态源。")}>Official-source AI provider outage/status dashboard for OpenAI, Claude, Gemini, Grok, and AWS.</p>
          <p class="meta"><span {_i18n_attrs("Last updated:", "上次页面更新时间：")}>Last updated:</span> <span {_i18n_attrs(generated_at_en, generated_at_zh)}>{html.escape(generated_at_en)}</span></p>
          <div class="cta-row">
            <a class="cta primary" href="{html.escape(repo_url, quote=True)}" rel="noreferrer" target="_blank" {_i18n_attrs("Star on GitHub", "在 GitHub 上 Star")}>Star on GitHub</a>
            <a class="cta" href="{html.escape(docs_url, quote=True)}" rel="noreferrer" target="_blank" {_i18n_attrs("Fork and self-host", "Fork 后自托管")}>Fork and self-host</a>
            <a class="cta" href="{html.escape(api_url, quote=True)}" rel="noreferrer" target="_blank" {_i18n_attrs("JSON API", "查看 JSON API")}>JSON API</a>
          </div>
        </div>
        <div class="hero-side">
          <div class="lang-switch" role="group" aria-label="Language">
            <button type="button" data-lang-button="en" aria-pressed="true">EN</button>
            <button type="button" data-lang-button="zh" aria-pressed="false">中文</button>
          </div>
          <div class="summary">
            <span class="badge critical" {_i18n_attrs(f"Critical {level_counts.get('critical', 0)}", f"严重 {level_counts.get('critical', 0)}")}>Critical {level_counts.get('critical', 0)}</span>
            <span class="badge warn" {_i18n_attrs(f"Warn {level_counts.get('warn', 0)}", f"预警 {level_counts.get('warn', 0)}")}>Warn {level_counts.get('warn', 0)}</span>
            <span class="badge ok" {_i18n_attrs(f"OK {level_counts.get('ok', 0)}", f"正常 {level_counts.get('ok', 0)}")}>OK {level_counts.get('ok', 0)}</span>
            <span class="badge unknown" {_i18n_attrs(f"Unknown {level_counts.get('unknown', 0)}", f"未知 {level_counts.get('unknown', 0)}")}>Unknown {level_counts.get('unknown', 0)}</span>
          </div>
          <nav class="header-actions" aria-label="Project links">
            {_html_link_i18n(repo_url, "GitHub repo", "GitHub 仓库")}
            {_html_link_i18n(actions_url, "Actions runs", "Actions 运行记录")}
          </nav>
        </div>
      </div>
    </header>
    <main class="wrap">
      <div class="status-banner {worst_level}">
        <strong {_i18n_attrs(status_title_en, status_title_zh)}>{html.escape(status_title_en)}</strong>
        <span class="meta" {_i18n_attrs("Data comes only from official provider status sources, sampled by GitHub Actions and published to GitHub Pages.", "数据仅来自官方状态源，由 GitHub Actions 定时采样并发布到 GitHub Pages。")}>Data comes only from official provider status sources, sampled by GitHub Actions and published to GitHub Pages.</span>
      </div>
      <div class="value-grid">
        <div class="value-card">
          <strong {_i18n_attrs("Official sources only", "官方源优先")}>Official sources only</strong>
          <p {_i18n_attrs("Uses provider status pages, RSS feeds, and public incident APIs instead of noisy third-party aggregators.", "使用 provider 官方状态页、RSS 或公开事件接口，避免第三方聚合造成的噪声。")}>Uses provider status pages, RSS feeds, and public incident APIs instead of noisy third-party aggregators.</p>
        </div>
        <div class="value-card">
          <strong {_i18n_attrs("Free GitHub hosting", "免费托管运行")}>Free GitHub hosting</strong>
          <p {_i18n_attrs("GitHub Actions samples providers, while GitHub Pages publishes the dashboard and JSON files.", "GitHub Actions 负责采样，GitHub Pages 发布页面和 JSON 文件。")}>GitHub Actions samples providers, while GitHub Pages publishes the dashboard and JSON files.</p>
        </div>
        <div class="value-card">
          <strong {_i18n_attrs("Reusable outputs", "可复用输出")}>Reusable outputs</strong>
          <p {_i18n_attrs("Publishes last_run.json, events.ndjson, and daily reports for dashboards, bots, and automations.", "发布 last_run.json、events.ndjson 和日报，方便接入自己的监控或机器人。")}>Publishes last_run.json, events.ndjson, and daily reports for dashboards, bots, and automations.</p>
        </div>
        <div class="value-card">
          <strong {_i18n_attrs("Clear signal boundary", "低误报边界")}>Clear signal boundary</strong>
          <p {_i18n_attrs("Official source failures show as unknown instead of being converted into provider outages.", "官方源抓取失败显示为未知，不直接伪造成服务故障。")}>Official source failures show as unknown instead of being converted into provider outages.</p>
        </div>
      </div>
      <div class="update-grid">
        <div class="update-item">
          <strong {_i18n_attrs("Update cadence", "更新频率")}>Update cadence</strong>
          <span class="meta" {_i18n_attrs("Runs every 5 minutes.", "每 5 分钟触发一次。")}>Runs every 5 minutes.</span>
        </div>
        <div class="update-item">
          <strong {_i18n_attrs("Trigger minutes", "触发时间")}>Trigger minutes</strong>
          <span class="meta" {_i18n_attrs("Every hour at 00, 05, 10, 15, 20, 25, 30, 35, 40, 45, 50, and 55.", "北京时间每小时 00、05、10、15、20、25、30、35、40、45、50、55 分。")}>Every hour at 00, 05, 10, 15, 20, 25, 30, 35, 40, 45, 50, and 55.</span>
        </div>
        <div class="update-item">
          <strong {_i18n_attrs("Next estimated run", "下一次预计触发")}>Next estimated run</strong>
          <span class="meta" {_i18n_attrs(next_schedule_at_en, next_schedule_at_zh)}>{html.escape(next_schedule_at_en)}</span>
        </div>
        <div class="update-item">
          <strong {_i18n_attrs("Visible freshness", "实际生效")}>Visible freshness</strong>
          <span class="meta" {_i18n_attrs("Usually updates seconds to minutes after a trigger, depending on Actions queueing and Pages cache.", "通常在触发后几十秒到数分钟内完成，取决于 GitHub Actions 排队和 Pages 缓存。")}>Usually updates seconds to minutes after a trigger, depending on Actions queueing and Pages cache.</span>
        </div>
      </div>
      <div class="grid">
        {''.join(cards) if cards else f'<p {_i18n_attrs("No data yet.", "暂无数据。")}>No data yet.</p>'}
      </div>
      <section>
        <div class="section-head">
          <h2 {_i18n_attrs("Public outputs", "公开输出")}>Public outputs</h2>
          <span class="meta" {_i18n_attrs("Readable by scripts, dashboards, and bots.", "可直接被脚本、看板或机器人读取。")}>Readable by scripts, dashboards, and bots.</span>
        </div>
        <div class="endpoint-grid">
          <div class="endpoint">
            <strong {_i18n_attrs("Latest snapshot", "最新快照")}>Latest snapshot</strong>
            <code>GET /last_run.json</code>
          </div>
          <div class="endpoint">
            <strong {_i18n_attrs("Event stream", "事件流")}>Event stream</strong>
            <code>GET /output/events.ndjson</code>
          </div>
          <div class="endpoint">
            <strong {_i18n_attrs("Daily report", "日报")}>Daily report</strong>
            <code>GET /reports/daily-report-YYYY-MM-DD.json</code>
          </div>
        </div>
      </section>
      <section>
        <div class="section-head">
          <h2 {_i18n_attrs("Active incidents", "进行中事件")}>Active incidents</h2>
          <span class="meta">{_html_link_i18n(repo_url, "Star / Fork on GitHub", "去 GitHub Star / Fork")}</span>
        </div>
        <table>
          <thead>
            <tr><th {_i18n_attrs("Service", "服务")}>Service</th><th {_i18n_attrs("Level", "等级")}>Level</th><th {_i18n_attrs("Incident", "事件")}>Incident</th><th {_i18n_attrs("Status", "状态")}>Status</th><th {_i18n_attrs("Link", "链接")}>Link</th></tr>
          </thead>
          <tbody>
            {''.join(incident_rows) if incident_rows else f'<tr><td colspan="5" {_i18n_attrs("No active incident reported by official sources.", "官方源未报告进行中事件。")}>No active incident reported by official sources.</td></tr>'}
          </tbody>
        </table>
      </section>
    </main>
    <script>
      (() => {{
        const storageKey = "ai-status-hub-language";
        const buttons = Array.from(document.querySelectorAll("[data-lang-button]"));
        const getStoredLanguage = () => {{
          try {{
            return localStorage.getItem(storageKey);
          }} catch (error) {{
            return null;
          }}
        }};
        const setStoredLanguage = (language) => {{
          try {{
            localStorage.setItem(storageKey, language);
          }} catch (error) {{}}
        }};
        const preferredLanguage = () => {{
          const stored = getStoredLanguage();
          if (stored === "en" || stored === "zh") {{
            return stored;
          }}
          return (navigator.language || "").toLowerCase().startsWith("zh") ? "zh" : "en";
        }};
        const applyLanguage = (language) => {{
          const nextLanguage = language === "zh" ? "zh" : "en";
          document.documentElement.lang = nextLanguage === "zh" ? "zh-CN" : "en";
          document.querySelectorAll("[data-i18n-en][data-i18n-zh]").forEach((node) => {{
            node.textContent = nextLanguage === "zh" ? node.dataset.i18nZh : node.dataset.i18nEn;
          }});
          buttons.forEach((button) => {{
            button.setAttribute("aria-pressed", button.dataset.langButton === nextLanguage ? "true" : "false");
          }});
          setStoredLanguage(nextLanguage);
        }};
        buttons.forEach((button) => {{
          button.addEventListener("click", () => applyLanguage(button.dataset.langButton));
        }});
        applyLanguage(preferredLanguage());
      }})();
    </script>
  </body>
</html>"""

    public_dir.mkdir(parents=True, exist_ok=True)
    write_public_assets(public_dir, generated_at_raw, worst_level)
    _atomic_write_text(public_dir / "index.html", html_body)
    _atomic_write_text(public_dir / "last_run.json", json.dumps(data, ensure_ascii=False, indent=2))


def load_services(config_path: Path) -> List[ServiceConfig]:
    with open(config_path, "r", encoding="utf-8-sig") as fh:
        raw = json.load(fh)
    if not isinstance(raw, dict) or not isinstance(raw.get("services"), list):
        raise ValueError("config must contain a services array")
    services = []
    names = set()
    for index, item in enumerate(raw["services"]):
        if not isinstance(item, dict):
            raise ValueError(f"services[{index}] must be an object")
        name = item.get("name")
        if not isinstance(name, str) or not name.strip() or name.strip() in names:
            raise ValueError(f"services[{index}] requires a unique non-empty name")
        name = name.strip()
        names.add(name)
        kind = item.get("kind")
        if kind not in ("statuspage", "gemini", "grok", "aws"):
            raise ValueError(f"{name}: invalid kind")
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ValueError(f"{name}: enabled must be a boolean")
        timeout, retries = item.get("timeout", 25), item.get("retries", 3)
        for field, number in (("timeout", timeout), ("retries", retries)):
            if type(number) is not int or number < 1:
                raise ValueError(f"{name}: {field} must be a positive integer")
        summary = _safe_http_url(item.get("summary_url"))
        if not summary:
            raise ValueError(f"{name}: invalid summary_url")
        source = item.get("source_url")
        if source is None or (isinstance(source, str) and not source.strip()):
            source = summary
        source = _safe_http_url(source)
        if not source:
            raise ValueError(f"{name}: invalid source_url")
        feed = _safe_http_url(item.get("feed_url"))
        if item.get("feed_url") is not None and not feed:
            raise ValueError(f"{name}: invalid feed_url")
        if enabled:
            services.append(ServiceConfig(name, kind, summary, source, feed, timeout=timeout, retries=retries))
    return services


def run_once(store: Store, config_path: Path, output_dir: Path, public_dir: Path,
             report_dir: Optional[Path] = None) -> Dict[str, Any]:
    services = load_services(config_path)
    run_id_map: Dict[str, int] = {}
    results: List[CheckResult] = []
    alerts: List[Dict[str, Any]] = []

    for config in services:
        try:
            result = collect_service(config)
        except Exception as exc:
            sampled = utciso()
            http_error = isinstance(exc, urllib.error.HTTPError)
            result = CheckResult(
                service=config.name,
                time=sampled,
                overall_status="error",
                components=[{"name": "Official source", "status": "unreachable"}],
                active_incidents=[],
                raw_score=score_from_level("unknown"),
                confidence=0.4 if http_error else 0.3,
                updated_at=sampled,
                updated_at_from_source=False,
                source_url=config.source_url,
                level="unknown",
                error=f"{exc.code} {exc.reason}" if http_error else str(exc),
            )

        if result.level == "unknown":
            result.raw_score = score_from_level("unknown")
        with store.transaction():
            service_alerts = evaluate_transition(store, result)
            run_id = store.save_run(result)
            for alert in service_alerts:
                store.save_alert(alert["service"], alert["type"], alert["level"], alert["message"], run_id)
        run_id_map[result.service] = run_id
        alerts.extend(service_alerts)
        results.append(result)

    payload = write_last_run(output_dir, results, alerts)
    # Serialize the event log read/replace cycle for monitors sharing this DB.
    with store.transaction():
        append_events_ndjson(output_dir, results, alerts, run_id_map)
    generate_daily_report(store, report_dir or DEFAULT_REPORT_DIR, utcnow())
    render_public_page(output_dir / "last_run.json", public_dir)
    store.prune(30)
    return payload


def loop_forever(store: Store, config_path: Path, interval: int, output_dir: Path, public_dir: Path,
                 report_dir: Optional[Path] = None) -> None:
    stop = threading.Event()

    def request_stop(signum, frame):
        stop.set()

    previous = {sig: signal.signal(sig, request_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                run_once(store, config_path, output_dir, public_dir, report_dir)
            except Exception as exc:
                print(f"Monitor run failed: {exc}", file=sys.stderr)
            stop.wait(max(0, interval - (time.monotonic() - started)))
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def parse_report_day(day: str) -> datetime:
    if len(day) != 10:
        raise ValueError(f"Invalid --day {day!r}: expected YYYY-MM-DD")
    try:
        parsed = datetime.strptime(day, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"Invalid --day {day!r}: expected a valid calendar date in YYYY-MM-DD format") from exc
    if parsed.date().isoformat() != day:
        raise ValueError(f"Invalid --day {day!r}: expected strict YYYY-MM-DD format")
    return parsed.replace(tzinfo=timezone.utc)


def _validate_cli_report_day(day: str) -> str:
    try:
        parse_report_day(day)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return day


def run_report(store: Store, day: Optional[str] = None, report_dir: Optional[Path] = None) -> Dict[str, Any]:
    if day is not None:
        dt = parse_report_day(day)
    else:
        dt = utcnow()
    return generate_daily_report(store, report_dir or DEFAULT_REPORT_DIR, now=dt)


def _positive_interval(value: str) -> int:
    interval = int(value)
    if interval < 1:
        raise argparse.ArgumentTypeError("interval must be at least 1 second")
    return interval


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AI Status Hub official-source provider status monitor")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to services config JSON")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="sqlite db path")
    parser.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR), help="output dir for last_run/events")
    parser.add_argument("--report-dir", default=str(DEFAULT_REPORT_DIR), help="daily report directory")
    parser.add_argument("--public-dir", default=str(DEFAULT_PUBLIC_DIR), help="GitHub Pages-like output dir")

    subparsers = parser.add_subparsers(dest="command", required=True)
    run = subparsers.add_parser("run", help="run one round")
    run.set_defaults(command="run")

    loop = subparsers.add_parser("loop", help="run repeatedly")
    loop.add_argument("--interval", type=_positive_interval, default=60, help="seconds between runs")
    loop.set_defaults(command="loop")

    report = subparsers.add_parser("report", help="generate report for a day")
    report.add_argument("--day", type=_validate_cli_report_day, required=False, help="YYYY-MM-DD")
    report.set_defaults(command="report")

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    store = Store(Path(args.db))
    try:
        config_path = Path(args.config)
        output_dir = Path(args.output_dir)
        public_dir = Path(args.public_dir)
        report_dir = Path(args.report_dir)

        if args.command == "run":
            result = run_once(store, config_path, output_dir, public_dir, report_dir)
            print(json.dumps(result, ensure_ascii=False, indent=2))
        elif args.command == "loop":
            loop_forever(store, config_path, args.interval, output_dir, public_dir, report_dir)
        elif args.command == "report":
            try:
                result = run_report(store, day=args.day, report_dir=report_dir)
            except ValueError as exc:
                print(f"Error: {exc}", file=sys.stderr)
                raise SystemExit(2) from exc
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            raise ValueError(f"Unsupported command: {args.command}")
    finally:
        store.close()


if __name__ == "__main__":
    main()
