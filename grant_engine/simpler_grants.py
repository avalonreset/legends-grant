"""Simpler.Grants.gov REST v1 adapter with dual-ID crosswalk and graceful keyless fallback.

Queries POST https://api.simpler.grants.gov/v1/opportunities/search when
SIMPLER_GRANTS_API_KEY is configured in the environment. Respects the
documented 60 req/min and 10,000 req/day rate limits, redacts credentials from
all stored requests and error records, and falls back gracefully without
crashing when SIMPLER_GRANTS_API_KEY is unset.
"""
import http.client
import json
import math
import os
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import digest, normalize, now, public_only
from .documents import public_url

BASE = "https://api.simpler.grants.gov/v1/"
ENDPOINT = BASE + "opportunities/search"
ALLOWED_HOST = "api.simpler.grants.gov"
API_KEY_ENV = "SIMPLER_GRANTS_API_KEY"
MAX_RESPONSE_BYTES = 10_000_000
DEFAULT_TIMEOUT = 30
RATE_LIMIT_PER_MINUTE = 60
RATE_LIMIT_PER_DAY = 10_000
MIN_REQUEST_INTERVAL_SECONDS = 60.0 / RATE_LIMIT_PER_MINUTE
MAX_QUERY_LENGTH = 350

STATUS_MAP = {
    "posted": "open",
    "forecasted": "forecast",
    "closed": "closed",
    "archived": "archived",
}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("API redirect refused")


class RateLimitError(RuntimeError):
    """Structured HTTP 429 rate-limit signal without echoing secrets."""

    def __init__(self, retry_after_seconds=None):
        super().__init__("Simpler.Grants.gov rate limit exceeded (HTTP 429)")
        self.status_code = 429
        self.retry_after_seconds = retry_after_seconds


def _close_http_error(exc):
    try:
        exc.close()
    except Exception:
        pass


def _is_valid_api_key(key):
    return isinstance(key, str) and bool(key) and all(0x21 <= ord(c) <= 0x7E for c in key)


def _parse_retry_after(headers):
    if not headers:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if raw is None:
        return None
    text = str(raw).strip()
    if len(text) <= 12 and re.fullmatch(r"\d+(?:\.\d+)?", text):
        value = float(text)
        if math.isfinite(value) and 0 <= value <= 86400:
            return int(value) if value.is_integer() else value
    return None


def _clean_str(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _extract_assistance_listings(item):
    raw = item.get("opportunity_assistance_listings")
    if not isinstance(raw, list):
        return []
    listings = []
    for entry in raw:
        if isinstance(entry, dict):
            num = _clean_str(entry.get("assistance_listing_number"))
            title = _clean_str(entry.get("program_title"))
            if num or title:
                listings.append({"number": num, "program_title": title})
        elif isinstance(entry, str) and entry.strip():
            listings.append({"number": entry.strip(), "program_title": None})
    return listings


def post(payload, api_key, *, timeout=DEFAULT_TIMEOUT):
    if not isinstance(api_key, str) or not api_key.strip():
        raise ValueError("SIMPLER_GRANTS_API_KEY is required")
    key = api_key.strip()
    if not _is_valid_api_key(key):
        raise ValueError("Invalid characters in API key")
    validated = public_url(ENDPOINT)
    if urlsplit(validated).hostname != ALLOWED_HOST:
        raise ValueError("Unexpected Simpler.Grants.gov host")
    request = Request(
        validated,
        json.dumps(payload).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "legends-grant/0.4 public-evidence",
            "X-API-Key": key,
        },
        method="POST",
    )
    try:
        with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as exc:
        if exc.code == 429:
            retry_after = _parse_retry_after(exc.headers)
            _close_http_error(exc)
            raise RateLimitError(retry_after) from None
        _close_http_error(exc)
        raise
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Response exceeds 10 MB bound")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Provider returned an unexpected schema")
    return public_only(data, redact=True)


def discover(
    query,
    limit=25,
    page_size=25,
    *,
    api_key=None,
    transport=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
    min_interval=MIN_REQUEST_INTERVAL_SECONDS,
):
    if transport is None:
        transport = post
    if (
        not isinstance(query, str)
        or not query.strip()
        or len(query.strip()) > MAX_QUERY_LENGTH
        or type(limit) is not int
        or type(page_size) is not int
        or not 1 <= limit <= 1000
        or not 1 <= page_size <= 100
    ):
        raise ValueError(f"Query required (1..{MAX_QUERY_LENGTH} chars); limit 1..1000; page_size 1..100")
    if (
        isinstance(min_interval, bool)
        or not isinstance(min_interval, (int, float))
        or not math.isfinite(min_interval)
        or not 0 <= min_interval <= 60
    ):
        raise ValueError("min_interval must be a finite number in 0..60")

    fetched = now()
    rate_limits = {
        "requests_per_minute": RATE_LIMIT_PER_MINUTE,
        "requests_per_day": RATE_LIMIT_PER_DAY,
        "min_interval_seconds": MIN_REQUEST_INTERVAL_SECONDS,
    }
    limitations = [
        "Keyword/index coverage only; overlaps Grants.gov and requires dual-ID crosswalk via legacy_opportunity_id",
        "Requires free Login.gov-issued SIMPLER_GRANTS_API_KEY (60 req/min, 10,000 req/day)",
        "No attachment retrieval or eligibility assessment",
        "No closure inferred from missing records; partial records are observations, never replacement datasets",
    ]

    raw_key = api_key if api_key is not None else os.environ.get(API_KEY_ENV, "")
    resolved_key = raw_key.strip() if isinstance(raw_key, str) else ""
    if not resolved_key:
        run = {
            "source_id": "simpler-grants",
            "fetched_at": fetched,
            "adapter_version": "0.4.1",
            "query": query.strip(),
            "limit": limit,
            "complete": False,
            "bounded": False,
            "status": "api_key_missing",
            "auth_configured": False,
            "source_unavailable": False,
            "fallback_recommended": "grants-gov",
            "note": (
                "SIMPLER_GRANTS_API_KEY is not set. Simpler.Grants.gov REST v1 requires a free "
                "Login.gov-issued API key from https://simpler.grants.gov/developers "
                "(60 req/min, 10,000 req/day). Keyless users can continue with "
                "'python -m grant_engine discover grants-gov --query ...'."
            ),
            "rate_limits": rate_limits,
            "pacing_sleeps": 0,
            "errors": [],
            "requests": [],
            "hit_count": None,
            "records_returned": 0,
            "cost": {"paid_calls": 0},
            "limitations": limitations,
        }
        return {"schema_version": 1, "records": [], "run": run}

    if not _is_valid_api_key(resolved_key):
        run = {
            "source_id": "simpler-grants",
            "fetched_at": fetched,
            "adapter_version": "0.4.1",
            "query": query.strip(),
            "limit": limit,
            "complete": False,
            "bounded": False,
            "status": "auth_error",
            "auth_configured": True,
            "source_unavailable": False,
            "rate_limits": rate_limits,
            "pacing_sleeps": 0,
            "errors": [
                {
                    "stage": "auth",
                    "page": 1,
                    "error_type": "ValueError",
                    "code": "auth_error",
                }
            ],
            "requests": [],
            "hit_count": None,
            "records_returned": 0,
            "cost": {"paid_calls": 0},
            "limitations": limitations,
        }
        return {"schema_version": 1, "records": [], "run": run}

    run = {
        "source_id": "simpler-grants",
        "fetched_at": fetched,
        "adapter_version": "0.4.1",
        "query": query.strip(),
        "limit": limit,
        "complete": False,
        "bounded": False,
        "status": "ok",
        "auth_configured": True,
        "source_unavailable": False,
        "rate_limits": rate_limits,
        "pacing_sleeps": 0,
        "errors": [],
        "requests": [],
        "hit_count": None,
        "records_returned": 0,
        "cost": {"paid_calls": 0},
    }
    records, seen = [], set()
    page = 1
    size = min(page_size, limit)
    last_request_at = None

    try:
        while len(records) < limit:
            if last_request_at is not None and min_interval > 0:
                elapsed = clock_fn() - last_request_at
                if elapsed < min_interval:
                    sleep_fn(min_interval - elapsed)
                    run["pacing_sleeps"] += 1

            request_payload = {
                "query": query.strip(),
                "filters": {
                    "opportunity_status": {
                        "one_of": ["forecasted", "posted"],
                    }
                },
                "pagination": {
                    "page_offset": page,
                    "page_size": size,
                    "sort_order": [
                        {
                            "order_by": "opportunity_id",
                            "sort_direction": "descending",
                        }
                    ],
                },
            }
            last_request_at = clock_fn()
            data = public_only(transport(request_payload, resolved_key), redact=True)
            if not isinstance(data, dict):
                raise ValueError("Unexpected response envelope")
            items = data.get("data")
            info = data.get("pagination_info")
            if not isinstance(items, list) or not isinstance(info, dict):
                raise ValueError("Unexpected Simpler.Grants.gov search schema")

            total = info.get("total_records")
            total_pages = info.get("total_pages")
            resp_offset = info.get("page_offset")
            resp_size = info.get("page_size")
            if (
                type(total) is not int
                or total < 0
                or type(total_pages) is not int
                or total_pages < 0
                or type(resp_offset) is not int
                or resp_offset != page
                or type(resp_size) is not int
                or resp_size != size
            ):
                raise ValueError("Unexpected pagination_info schema")
            if len(items) > size or len(seen) + len(items) > total:
                raise ValueError("Response exceeds requested page size or declared total")
            if run["hit_count"] is not None and total != run["hit_count"]:
                raise ValueError("Result count changed during pagination; rerun required")

            run["hit_count"] = total
            # Headers (including X-API-Key) are intentionally excluded from stored requests.
            run["requests"].append(
                {
                    "endpoint": ENDPOINT,
                    "request": request_payload,
                    "response": data,
                    "sha256": digest(data),
                }
            )

            if not items and len(seen) < total:
                raise ValueError("Empty page before total_records")

            for item in items[: limit - len(records)]:
                if not isinstance(item, dict):
                    raise ValueError("Invalid opportunity item")
                simpler_id = _clean_str(item.get("opportunity_id"))
                if not simpler_id or simpler_id in seen:
                    raise ValueError("Missing or repeated Simpler opportunity identifier")
                title = (
                    _clean_str(item.get("opportunity_title"))
                    or _clean_str(item.get("opportunity_number"))
                    or f"Untitled opportunity ({simpler_id})"
                )
                seen.add(simpler_id)

                legacy_raw = item.get("legacy_opportunity_id")
                legacy_id = _clean_str(legacy_raw)
                summary = item.get("summary") if isinstance(item.get("summary"), dict) else {}
                raw_status = _clean_str(item.get("opportunity_status"))
                status = STATUS_MAP.get(raw_status.lower(), "unknown") if raw_status else "unknown"
                instruments = summary.get("funding_instruments")
                is_confirmed_grant = (
                    isinstance(instruments, list)
                    and bool(instruments)
                    and all(isinstance(inst, str) and inst.lower() in {"grant", "cooperative_agreement"} for inst in instruments)
                )
                assistance_listings = _extract_assistance_listings(item)
                grants_gov_url = (
                    f"https://www.grants.gov/search-results-detail/{quote(legacy_id, safe='')}"
                    if legacy_id
                    else None
                )

                record = {
                    "source_id": "simpler-grants",
                    "program_id": "unresolved-program:" + simpler_id,
                    "cycle_id": simpler_id,
                    "record_type": "opportunity",
                    "status": status,
                    "title": title,
                    "url": f"https://simpler.grants.gov/opportunity/{quote(simpler_id, safe='')}",
                    "retrieved_at": fetched,
                    "evidence": {
                        "simpler_opportunity": item,
                        "endpoint": ENDPOINT,
                        "sha256": digest(item),
                    },
                    "metadata": {
                        "authority": "official-federal-index",
                        "simpler_opportunity_id": simpler_id,
                        "legacy_opportunity_id": legacy_id,
                        "grants_gov_id": legacy_id,
                        "grants_gov_url": grants_gov_url,
                        "opportunity_number": _clean_str(item.get("opportunity_number")),
                        "agency": _clean_str(item.get("agency_name") or item.get("agency_code")),
                        "top_level_agency": _clean_str(item.get("top_level_agency_name")),
                        "assistance_listings": assistance_listings,
                        "program_identity": "unresolved",
                        "open_date_raw": _clean_str(summary.get("post_date")),
                        "close_date_raw": _clean_str(summary.get("close_date")),
                        # Textual deadline (e.g. "see notice") when close_date is null upstream.
                        "close_date_description_raw": _clean_str(summary.get("close_date_description")),
                        "award_floor": summary.get("award_floor"),
                        "award_ceiling": summary.get("award_ceiling"),
                        "instrument_raw": instruments,
                        "is_confirmed_grant": is_confirmed_grant,
                        "eligibility": "unassessed",
                        "attachments_fetched": False,
                        "crosswalk_note": (
                            "Crosswalk legacy_opportunity_id against grants-gov cycle_id to avoid double-counting."
                            if legacy_id
                            else "No legacy_opportunity_id supplied on this Simpler.Grants.gov record."
                        ),
                    },
                }
                records.append(normalize(record))

            if page >= total_pages or len(seen) >= total:
                run["complete"] = len(seen) == total
                if len(seen) < total and len(records) < limit:
                    raise ValueError("Pages ended before total_records")
                break
            page += 1
    except RateLimitError as exc:
        run["status"] = "rate_limited"
        run["complete"] = False
        run["errors"].append(
            {
                "stage": "search",
                "page": page,
                "error_type": "RateLimitError",
                "code": "rate_limited",
                "http_status": 429,
                "retry_after_seconds": exc.retry_after_seconds,
            }
        )
    except HTTPError as exc:
        code = exc.code
        headers = exc.headers
        _close_http_error(exc)
        run["complete"] = False
        if code == 429:
            run["status"] = "rate_limited"
            run["errors"].append(
                {
                    "stage": "search",
                    "page": page,
                    "error_type": "RateLimitError",
                    "code": "rate_limited",
                    "http_status": 429,
                    "retry_after_seconds": _parse_retry_after(headers),
                }
            )
        elif code in (401, 403):
            run["status"] = "auth_error"
            run["errors"].append(
                {
                    "stage": "search",
                    "page": page,
                    "error_type": "HTTPError",
                    "code": "auth_error",
                    "http_status": code,
                }
            )
        elif 400 <= code < 500 and code not in (404, 408):
            run["status"] = "invalid_request"
            run["source_unavailable"] = False
            run["errors"].append(
                {
                    "stage": "search",
                    "page": page,
                    "error_type": "HTTPError",
                    "code": "invalid_request",
                    "http_status": code,
                }
            )
        else:
            run["status"] = "source_unavailable"
            run["source_unavailable"] = True
            run["errors"].append(
                {
                    "stage": "search",
                    "page": page,
                    "error_type": "HTTPError",
                    "code": "source_unavailable",
                    "http_status": code,
                }
            )
    except (URLError, TimeoutError, OSError, http.client.HTTPException) as exc:
        run["status"] = "source_unavailable"
        run["source_unavailable"] = True
        run["complete"] = False
        run["errors"].append(
            {
                "stage": "search",
                "page": page,
                "error_type": type(exc).__name__,
                "code": "source_unavailable",
            }
        )
    except Exception as exc:
        run["status"] = "schema_error"
        run["complete"] = False
        # Never include remote exception text: it may contain credentials.
        run["errors"].append(
            {
                "stage": "search",
                "page": page,
                "error_type": type(exc).__name__,
                "code": "schema_error",
            }
        )

    run["records_returned"] = len(records)
    run["bounded"] = run["hit_count"] is not None and run["hit_count"] > len(records)
    if run["complete"] and not run["errors"]:
        run["status"] = "empty" if not records else "ok"
    run["limitations"] = limitations
    return {"schema_version": 1, "records": records, "run": run}
