"""Keyless USAspending API v2 historical-award adapter.

Queries POST https://api.usaspending.gov/api/v2/search/spending_by_award/
without an API key ($0 public federal API) and returns typed
``historical_award`` evidence records so proposals can cite real past federal
awards in the applicant's sector. Historical awards never establish an open
competition or applicant eligibility.
"""
import http.client
import json
import math
import re
from datetime import datetime
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .core import digest, jurisdiction_tag, normalize, now, public_only
from .documents import public_url

BASE = "https://api.usaspending.gov/api/v2/"
ENDPOINT = BASE + "search/spending_by_award/"
ALLOWED_HOST = "api.usaspending.gov"
MAX_RESPONSE_BYTES = 10_000_000
DEFAULT_TIMEOUT = 30
# Official USAspending assistance/grant award type codes:
# 02=Block Grant, 03=Formula Grant, 04=Project Grant, 05=Cooperative Agreement.
DEFAULT_AWARD_TYPE_CODES = ("02", "03", "04", "05")
DEFAULT_FIELDS = (
    "Award ID",
    "Recipient Name",
    "Award Amount",
    "Total Outlays",
    "Description",
    "Start Date",
    "End Date",
    "Awarding Agency",
    "Awarding Sub Agency",
    "Award Type",
    "CFDA Number",
    "generated_internal_id",
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("API redirect refused")


def _clean_str(value):
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    return text or None


def _close_http_error(exc):
    try:
        exc.close()
    except Exception:
        pass


def _clean_amount(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            val = float(value)
        except OverflowError:
            return None
        return val if math.isfinite(val) else None
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            val = float(stripped)
        except (ValueError, OverflowError):
            return None
        return val if math.isfinite(val) else None
    return None


def _extract_cfda(item):
    for key in ("CFDA Number", "Assistance Listing", "cfda_number"):
        raw = item.get(key)
        if raw is None:
            continue
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
        if isinstance(raw, list):
            parts = [str(part).strip() for part in raw if part is not None and str(part).strip()]
            if parts:
                return ", ".join(parts)
        if isinstance(raw, dict):
            code = _clean_str(raw.get("cfda_number") or raw.get("number") or raw.get("value"))
            if code:
                return code
    return None


def _validate_iso_date(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value.strip()):
        raise ValueError(f"{label} must be YYYY-MM-DD")
    cleaned = value.strip()
    try:
        datetime.strptime(cleaned, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"{label} is not a valid calendar date") from None
    return cleaned


def post(payload, *, timeout=DEFAULT_TIMEOUT):
    validated = public_url(ENDPOINT)
    if urlsplit(validated).hostname != ALLOWED_HOST:
        raise ValueError("Unexpected USAspending host")
    request = Request(
        validated,
        json.dumps(payload).encode("utf-8"),
        {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "legends-grant/0.4 public-evidence",
        },
        method="POST",
    )
    with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
        raw = response.read(MAX_RESPONSE_BYTES + 1)
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ValueError("Response exceeds 10 MB bound")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Provider returned an unexpected schema")
    return public_only(data, redact=True)


def _classify_error(exc, page):
    if isinstance(exc, HTTPError):
        code = exc.code
        _close_http_error(exc)
        if 400 <= code < 500 and code not in (401, 403, 404, 408, 429):
            return (
                {
                    "stage": "search",
                    "page": page,
                    "error_type": "HTTPError",
                    "code": "invalid_request",
                    "http_status": code,
                },
                "invalid_request",
                False,
            )
        return (
            {
                "stage": "search",
                "page": page,
                "error_type": "HTTPError",
                "code": "source_unavailable",
                "http_status": code,
            },
            "source_unavailable",
            True,
        )
    if isinstance(exc, (URLError, TimeoutError, OSError, http.client.HTTPException)):
        return (
            {
                "stage": "search",
                "page": page,
                "error_type": type(exc).__name__,
                "code": "source_unavailable",
            },
            "source_unavailable",
            True,
        )
    return (
        {
            "stage": "search",
            "page": page,
            "error_type": type(exc).__name__,
            "code": "schema_error",
        },
        "schema_error",
        False,
    )


def discover(
    query,
    limit=25,
    page_size=25,
    *,
    state=None,
    start_date=None,
    end_date=None,
    award_type_codes=DEFAULT_AWARD_TYPE_CODES,
    transport=None,
):
    if transport is None:
        transport = post
    if (
        not isinstance(query, str)
        or not query.strip()
        or type(limit) is not int
        or type(page_size) is not int
        or not 1 <= limit <= 1000
        or not 1 <= page_size <= 100
    ):
        raise ValueError("Query required; limit 1..1000; page_size 1..100")

    codes = [str(code).strip() for code in award_type_codes if isinstance(code, str) and code.strip()]
    if not codes:
        raise ValueError("At least one award_type_code is required")

    state_code = None
    if state is not None and str(state).strip():
        state_code = jurisdiction_tag(state)
        if not re.fullmatch(r"[A-Z]{2}", state_code):
            raise ValueError("state must be a 2-letter US state or territory code")

    period = None
    if start_date is not None or end_date is not None:
        if not start_date or not end_date:
            raise ValueError("start_date and end_date must both be supplied together")
        start_clean = _validate_iso_date(start_date, "start_date")
        end_clean = _validate_iso_date(end_date, "end_date")
        if start_clean > end_clean:
            raise ValueError("start_date must be on or before end_date")
        period = [{"start_date": start_clean, "end_date": end_clean}]

    fetched = now()
    filters = {
        "keywords": [query.strip()],
        "award_type_codes": codes,
    }
    if state_code:
        filters["recipient_locations"] = [{"country": "USA", "state": state_code}]
    if period:
        filters["time_period"] = period

    run = {
        "source_id": "usaspending",
        "fetched_at": fetched,
        "adapter_version": "0.4.0",
        "query": query.strip(),
        "filters": filters,
        "limit": limit,
        "complete": False,
        "bounded": False,
        "status": "ok",
        "source_unavailable": False,
        "errors": [],
        "requests": [],
        "hit_count": None,
        "records_returned": 0,
        "cost": {"paid_calls": 0},
    }
    records, seen = [], set()
    page = 1
    size = min(page_size, limit)
    has_more = False

    try:
        while len(records) < limit:
            request_payload = {
                "fields": list(DEFAULT_FIELDS),
                "filters": filters,
                "page": page,
                "limit": size,
                "sort": "Award Amount",
                "order": "desc",
                "subawards": False,
            }
            data = public_only(transport(request_payload), redact=True)
            if not isinstance(data, dict):
                raise ValueError("Unexpected response envelope")
            items = data.get("results")
            page_meta = data.get("page_metadata")
            if not isinstance(items, list):
                raise ValueError("Unexpected results schema")
            if page_meta is not None and not isinstance(page_meta, dict):
                raise ValueError("Unexpected page_metadata schema")
            page_meta = page_meta or {}
            resp_page = page_meta.get("page", page)
            has_next = page_meta.get("hasNext", False)
            if type(resp_page) is not int or resp_page != page:
                raise ValueError("Provider ignored pagination page")
            if type(has_next) is not bool:
                raise ValueError("Invalid hasNext flag")
            if len(items) > size:
                raise ValueError("Response exceeds requested page size")
            declared_total = page_meta.get("total")
            if declared_total is not None:
                if type(declared_total) is not int or declared_total < 0:
                    raise ValueError("Invalid declared total")
                if run["hit_count"] is not None and declared_total != run["hit_count"]:
                    raise ValueError("Result count changed during pagination")
                if len(seen) + len(items) > declared_total:
                    raise ValueError("Response exceeds declared total")
                run["hit_count"] = declared_total

            run["requests"].append(
                {
                    "endpoint": ENDPOINT,
                    "request": request_payload,
                    "response": data,
                    "sha256": digest(data),
                }
            )

            if not items:
                if has_next or (run["hit_count"] is not None and len(seen) < run["hit_count"]):
                    raise ValueError("Empty page before remaining results")
                run["complete"] = True
                break

            remaining = limit - len(records)
            batch = items[:remaining]
            truncated_page = len(items) > remaining

            for item in batch:
                if not isinstance(item, dict):
                    raise ValueError("Invalid award record")
                gen_id = _clean_str(item.get("generated_internal_id"))
                award_id = _clean_str(item.get("Award ID"))
                internal_id = _clean_str(item.get("internal_id"))
                cycle_id = gen_id or award_id or internal_id
                if not cycle_id or cycle_id in seen:
                    raise ValueError("Missing or repeated historical award identifier")
                seen.add(cycle_id)

                recipient = _clean_str(item.get("Recipient Name")) or "Unknown recipient"
                description = _clean_str(item.get("Description"))
                agency = _clean_str(item.get("Awarding Agency"))
                sub_agency = _clean_str(item.get("Awarding Sub Agency"))
                award_type = _clean_str(item.get("Award Type"))
                cfda = _extract_cfda(item)
                award_amount = _clean_amount(item.get("Award Amount"))
                total_outlays = _clean_amount(item.get("Total Outlays"))
                period_start = _clean_str(item.get("Start Date"))
                period_end = _clean_str(item.get("End Date"))

                compact_description = " ".join(description.split()) if description else None
                title_detail = (
                    compact_description[:120] + ("..." if len(compact_description) > 120 else "")
                    if compact_description
                    else (award_id or cycle_id)
                )
                title = f"{recipient} - {title_detail}"
                url = (
                    f"https://www.usaspending.gov/award/{quote(gen_id, safe='')}"
                    if gen_id
                    else "https://www.usaspending.gov/search"
                )
                program_id = (
                    f"assistance-listing:{cfda}"
                    if cfda
                    else f"usaspending-award:{cycle_id}"
                )
                is_grant = bool(
                    award_type and any(tok in award_type.lower() for tok in ("grant", "cooperative agreement"))
                )

                record = {
                    "source_id": "usaspending",
                    "program_id": program_id,
                    "cycle_id": cycle_id,
                    "record_type": "historical_award",
                    "status": "archived",
                    "title": title,
                    "url": url,
                    "retrieved_at": fetched,
                    "evidence": {
                        "award": item,
                        "endpoint": ENDPOINT,
                        "sha256": digest(item),
                    },
                    "metadata": {
                        "authority": "official-federal-historical-award",
                        "award_id": award_id,
                        "generated_internal_id": gen_id,
                        "recipient": recipient,
                        "award_amount": award_amount,
                        "total_outlays": total_outlays,
                        "agency": agency,
                        "sub_agency": sub_agency,
                        "assistance_listing": cfda,
                        "cfda_number": cfda,
                        "award_type": award_type,
                        "period_start": period_start,
                        "period_end": period_end,
                        "period": {"start_date": period_start, "end_date": period_end},
                        "description": description,
                        "jurisdictions": [state_code] if state_code else ["US"],
                        "instrument_raw": award_type,
                        "is_confirmed_grant": is_grant,
                        "is_open_opportunity": False,
                        "eligibility": "unassessed",
                        "attachments_fetched": False,
                    },
                }
                records.append(normalize(record))

            if truncated_page or (len(records) >= limit and has_next):
                has_more = True
                break
            if not has_next:
                if run["hit_count"] is not None and len(seen) < run["hit_count"]:
                    raise ValueError("Pages ended before declared total")
                run["complete"] = True
                break
            page += 1
    except Exception as exc:
        err, status_label, unavailable = _classify_error(exc, page)
        run["errors"].append(err)
        run["status"] = status_label
        run["source_unavailable"] = unavailable
        run["complete"] = False

    run["records_returned"] = len(records)
    if run["complete"]:
        if run["hit_count"] is None:
            run["hit_count"] = len(records)
        run["bounded"] = False
        run["status"] = "empty" if not records else "ok"
    else:
        run["bounded"] = has_more or (
            run["hit_count"] is not None and run["hit_count"] > len(records)
        )

    run["limitations"] = [
        "Historical federal award evidence only; never establishes an open competition or future funding",
        "Default award_type_codes filter to grants and cooperative agreements (02, 03, 04, 05)",
        "Keyword search coverage only; no eligibility assessment or notice retrieval",
        "Award amounts and outlays reflect USAspending reporting snapshots and may lag agency systems",
    ]
    return {"schema_version": 1, "records": records, "run": run}
