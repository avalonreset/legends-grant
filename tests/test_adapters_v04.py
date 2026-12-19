"""Hermetic unit tests for v0.4.0 adapters, outage classification, and routes.json."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import grant_engine
from grant_engine.__main__ import main, write as cli_write
from grant_engine.common_grants import discover as discover_common
from grant_engine.core import Store, canonical, normalize, public_only, report
from grant_engine.search import search
from grant_engine.simpler_grants import (
    API_KEY_ENV,
    MAX_QUERY_LENGTH,
    NoRedirect as SimplerNoRedirect,
    RateLimitError,
    _parse_retry_after,
    discover as discover_simpler,
    post as simpler_post,
)
from grant_engine.usaspending import (
    NoRedirect as UsaSpendingNoRedirect,
    _clean_amount,
    discover as discover_usaspending,
    post as usaspending_post,
)

ROOT = Path(__file__).resolve().parents[1]


class _FakeHTTPResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeOpener:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        return self.handler(request, timeout)


class _TrackedHTTPError(HTTPError):
    def __init__(self, url, code, msg, hdrs, fp=None):
        super().__init__(url, code, msg, hdrs, fp)
        self.closed = False

    def close(self):
        self.closed = True
        super().close()


class USAspendingAdapterTests(unittest.TestCase):
    def _sample_award(self, idx=1):
        return {
            "internal_id": 1000 + idx,
            "Award ID": f"2025-WF-{idx:03d}",
            "Recipient Name": f"PENNSYLVANIA WORKFORCE ORG {idx}",
            "Award Amount": 250000.5 * idx,
            "Total Outlays": 120000.0 * idx,
            "Description": f"Regional clean energy training cohort {idx}",
            "Start Date": "2025-01-01",
            "End Date": "2026-12-31",
            "Awarding Agency": "Department of Labor",
            "Awarding Sub Agency": "Employment and Training Administration",
            "Award Type": "Project Grant (B)",
            "CFDA Number": "17.270",
            "generated_internal_id": f"ASST_NON_2025WF{idx:03d}_1600",
        }

    def test_redirect_refused(self):
        with self.assertRaises(ValueError):
            UsaSpendingNoRedirect().redirect_request(None, None, 302, "", {}, "http://127.0.0.1/private")

    def test_post_sends_https_json_enforces_size_and_redacts_secrets(self):
        body = json.dumps(
            {
                "results": [self._sample_award(1)],
                "page_metadata": {"page": 1, "hasNext": False},
                "access_token": "SECRET-TOKEN",
            }
        ).encode("utf-8")
        opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(body))
        with patch("grant_engine.usaspending.build_opener", return_value=opener):
            data = usaspending_post({"filters": {"keywords": ["workforce"]}})
        self.assertEqual(len(opener.requests), 1)
        req, timeout = opener.requests[0]
        self.assertEqual(req.full_url, "https://api.usaspending.gov/api/v2/search/spending_by_award/")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(timeout, 30)
        self.assertNotIn("access_token", data)
        self.assertNotIn("SECRET-TOKEN", json.dumps(data))

    def test_post_rejects_oversized_response(self):
        opener = _FakeOpener(lambda req, timeout: _FakeHTTPResponse(b"x" * 10_000_001))
        with patch("grant_engine.usaspending.build_opener", return_value=opener), self.assertRaises(ValueError):
            usaspending_post({"filters": {"keywords": ["workforce"]}})

    def test_discover_returns_typed_historical_awards_and_ingests_cleanly(self):
        calls = []

        def transport(payload):
            calls.append(payload)
            page = payload["page"]
            if page == 1:
                return {
                    "results": [self._sample_award(1), self._sample_award(2)],
                    "page_metadata": {"page": 1, "hasNext": True},
                }
            return {
                "results": [self._sample_award(3)],
                "page_metadata": {"page": 2, "hasNext": False},
            }

        packet = discover_usaspending(
            "workforce training",
            limit=5,
            page_size=2,
            state="pa",
            start_date="2025-01-01",
            end_date="2026-12-31",
            transport=transport,
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["filters"]["award_type_codes"], ["02", "03", "04", "05"])
        self.assertEqual(calls[0]["filters"]["recipient_locations"], [{"country": "USA", "state": "PA"}])
        self.assertEqual(
            calls[0]["filters"]["time_period"],
            [{"start_date": "2025-01-01", "end_date": "2026-12-31"}],
        )
        run = packet["run"]
        self.assertTrue(run["complete"])
        self.assertFalse(run["bounded"])
        self.assertFalse(run["source_unavailable"])
        self.assertEqual(run["status"], "ok")
        self.assertEqual(run["cost"]["paid_calls"], 0)
        self.assertEqual(len(packet["records"]), 3)

        first = packet["records"][0]
        normalize(first)
        self.assertEqual(first["source_id"], "usaspending")
        self.assertEqual(first["record_type"], "historical_award")
        self.assertEqual(first["status"], "archived")
        self.assertEqual(first["program_id"], "assistance-listing:17.270")
        self.assertEqual(first["url"], "https://www.usaspending.gov/award/ASST_NON_2025WF001_1600")
        meta = first["metadata"]
        self.assertEqual(meta["recipient"], "PENNSYLVANIA WORKFORCE ORG 1")
        self.assertEqual(meta["award_amount"], 250000.5)
        self.assertEqual(meta["agency"], "Department of Labor")
        self.assertEqual(meta["cfda_number"], "17.270")
        self.assertEqual(meta["assistance_listing"], "17.270")
        self.assertEqual(meta["period"], {"start_date": "2025-01-01", "end_date": "2026-12-31"})
        self.assertFalse(meta["is_open_opportunity"])
        self.assertEqual(meta["eligibility"], "unassessed")

        store = Store(":memory:")
        try:
            self.assertEqual(store.ingest(packet), 3)
            self.assertTrue(store.check()["ok"])
            found = search(store.export(), "clean energy", record_type="historical_award", jurisdiction="PA")
            self.assertEqual(found["matched_count"], 3)
            self.assertIn("not_an_opportunity_record", found["results"][0]["labels"])
            self.assertIn("not_observed_open", found["results"][0]["labels"])
        finally:
            store.close()

    def test_discover_bounded_limit_marks_incomplete_and_bounded(self):
        def transport(payload):
            awards = [self._sample_award(1), self._sample_award(2)][: payload["limit"]]
            return {
                "results": awards,
                "page_metadata": {"page": 1, "hasNext": True},
            }

        packet = discover_usaspending("workforce", limit=1, page_size=2, transport=transport)
        self.assertFalse(packet["run"]["complete"])
        self.assertTrue(packet["run"]["bounded"])
        self.assertEqual(packet["run"]["errors"], [])
        self.assertEqual(len(packet["records"]), 1)

    def test_discover_rejects_oversized_page(self):
        def transport(payload):
            return {
                "results": [self._sample_award(1), self._sample_award(2)],
                "page_metadata": {"page": 1, "hasNext": True},
            }

        packet = discover_usaspending("workforce", limit=1, page_size=2, transport=transport)
        self.assertFalse(packet["run"]["complete"])
        self.assertEqual(packet["run"]["status"], "schema_error")
        self.assertEqual(packet["records"], [])
        self.assertTrue(packet["run"]["errors"])

    def test_discover_http_and_network_errors_classified_and_sanitized(self):
        def http_fail(payload):
            raise HTTPError(
                "https://api.usaspending.gov/api/v2/search/spending_by_award/",
                503,
                "SECRET-UPSTREAM-MSG",
                Message(),
                None,
            )

        packet = discover_usaspending("workforce", transport=http_fail)
        self.assertFalse(packet["run"]["complete"])
        self.assertTrue(packet["run"]["source_unavailable"])
        self.assertEqual(packet["run"]["status"], "source_unavailable")
        self.assertEqual(packet["run"]["errors"][0]["http_status"], 503)
        self.assertNotIn("SECRET-UPSTREAM-MSG", json.dumps(packet))

    def test_discover_validates_inputs(self):
        for kwargs in (
            {"query": "   "},
            {"query": "workforce", "limit": 0},
            {"query": "workforce", "limit": True},
            {"query": "workforce", "page_size": 101},
            {"query": "workforce", "state": "PENNSYLVANIA"},
            {"query": "workforce", "start_date": "2025-01-01"},
            {"query": "workforce", "start_date": "2026-01-01", "end_date": "2025-01-01"},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                discover_usaspending(**kwargs)

    def test_discover_classifies_4xx_invalid_request_vs_outage_and_closes_http_error(self):
        for status_code, expected_status, expected_unavailable in (
            (400, "invalid_request", False),
            (422, "invalid_request", False),
            (404, "source_unavailable", True),
            (408, "source_unavailable", True),
            (429, "source_unavailable", True),
            (503, "source_unavailable", True),
        ):
            with self.subTest(status_code=status_code):
                err = _TrackedHTTPError(
                    "https://api.usaspending.gov/api/v2/search/spending_by_award/",
                    status_code,
                    "err",
                    Message(),
                    None,
                )

                def fail(payload, exc=err):
                    raise exc

                packet = discover_usaspending("workforce", transport=fail)
                self.assertTrue(err.closed)
                self.assertEqual(packet["run"]["status"], expected_status)
                self.assertEqual(packet["run"]["source_unavailable"], expected_unavailable)
                self.assertEqual(packet["run"]["errors"][0]["code"], expected_status)
                self.assertEqual(packet["run"]["errors"][0]["http_status"], status_code)

    def test_state_scoped_usaspending_does_not_match_other_states(self):
        def transport(payload):
            return {
                "results": [self._sample_award(1)],
                "page_metadata": {"page": 1, "hasNext": False},
            }

        pa_packet = discover_usaspending("workforce", state="PA", transport=transport)
        store = Store(":memory:")
        try:
            self.assertEqual(store.ingest(pa_packet), 1)
            pa_hits = search(store.export(), "clean energy", jurisdiction="PA")
            self.assertEqual(pa_hits["matched_count"], 1)
            self.assertEqual(pa_hits["results"][0]["source_jurisdictions"], ["PA"])
            us_hits = search(store.export(), "clean energy", jurisdiction="US")
            self.assertEqual(us_hits["matched_count"], 1)
            ca_hits = search(store.export(), "clean energy", jurisdiction="CA")
            self.assertEqual(ca_hits["matched_count"], 0)
        finally:
            store.close()

        unscoped_packet = discover_usaspending("workforce", transport=transport)
        store2 = Store(":memory:")
        try:
            self.assertEqual(store2.ingest(unscoped_packet), 1)
            ca_hits_unscoped = search(store2.export(), "clean energy", jurisdiction="CA")
            self.assertEqual(ca_hits_unscoped["matched_count"], 1)
            self.assertEqual(ca_hits_unscoped["results"][0]["source_jurisdictions"], ["US"])
        finally:
            store2.close()

    def test_clean_amount_rejects_non_finite_and_overflow_and_collapses_title_newlines(self):
        for bad in ("NaN", "Infinity", "-Infinity", "1e500", float("nan"), float("inf"), float("-inf"), 10**400):
            with self.subTest(bad=repr(bad)):
                self.assertIsNone(_clean_amount(bad))

        award = self._sample_award(1)
        award["Award Amount"] = "NaN"
        award["Total Outlays"] = "1e500"
        award["Description"] = "Line one\r\nLine two\t  Line three"

        packet = discover_usaspending(
            "workforce",
            transport=lambda payload: {"results": [award], "page_metadata": {"page": 1, "hasNext": False}},
        )
        self.assertEqual(packet["run"]["status"], "ok")
        rec = packet["records"][0]
        self.assertIsNone(rec["metadata"]["award_amount"])
        self.assertIsNone(rec["metadata"]["total_outlays"])
        self.assertNotIn("\n", rec["title"])
        self.assertNotIn("\r", rec["title"])
        self.assertIn("Line one Line two Line three", rec["title"])
        json.dumps(packet, allow_nan=False)


class SimplerGrantsAdapterTests(unittest.TestCase):
    def _sample_item(self, idx=1, legacy_id=356700):
        return {
            "opportunity_id": f"00000000-0000-4000-8000-00000000000{idx}",
            "legacy_opportunity_id": legacy_id + idx if legacy_id is not None else None,
            "opportunity_number": f"DOL-ETA-2026-00{idx}",
            "opportunity_title": f"Simpler Workforce Grant {idx}",
            "opportunity_status": "posted",
            "agency_code": "DOL-ETA",
            "agency_name": "Employment and Training Administration",
            "top_level_agency_name": "Department of Labor",
            "opportunity_assistance_listings": [
                {"assistance_listing_number": "17.270", "program_title": "Reentry Employment"}
            ],
            "summary": {
                "summary_description": f"Federal workforce readiness training award {idx}",
                "post_date": "2026-10-01",
                "close_date": "2027-02-15",
                "award_floor": 50000,
                "award_ceiling": 500000,
                "funding_instruments": ["grant"],
            },
        }

    def test_redirect_refused(self):
        with self.assertRaises(ValueError):
            SimplerNoRedirect().redirect_request(None, None, 302, "", {}, "http://127.0.0.1/private")

    def test_close_date_description_promoted_when_close_date_null(self):
        see_notice = self._sample_item(1)
        see_notice["summary"]["close_date"] = None
        see_notice["summary"]["close_date_description"] = "  Applications accepted until funds are exhausted; see notice.  "
        dated = self._sample_item(2)

        def transport(payload, key):
            return {
                "status_code": 200,
                "message": "Success",
                "data": [see_notice, dated],
                "pagination_info": {"page_offset": 1, "page_size": 2, "total_records": 2, "total_pages": 1},
            }

        with patch.dict(os.environ, {API_KEY_ENV: "SIMPLER-TEST-KEY"}):
            packet = discover_simpler(
                "workforce", limit=2, page_size=2, transport=transport, sleep_fn=lambda seconds: None
            )

        first, second = packet["records"]
        self.assertIsNone(first["metadata"]["close_date_raw"])
        self.assertEqual(
            first["metadata"]["close_date_description_raw"],
            "Applications accepted until funds are exhausted; see notice.",
        )
        # Raw upstream item stays lossless, including the untrimmed description.
        self.assertEqual(
            first["evidence"]["simpler_opportunity"]["summary"]["close_date_description"],
            see_notice["summary"]["close_date_description"],
        )
        self.assertEqual(second["metadata"]["close_date_raw"], "2027-02-15")
        self.assertIsNone(second["metadata"]["close_date_description_raw"])
        self.assertEqual(packet["run"]["adapter_version"], "0.4.1")
        store = Store(":memory:")
        try:
            self.assertEqual(store.ingest(packet), 2)
            self.assertTrue(store.check()["ok"])
        finally:
            store.close()

    def test_graceful_keyless_fallback_when_env_unset(self):
        called = []

        def transport(payload, key):
            called.append((payload, key))
            return {}

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(API_KEY_ENV, None)
            packet = discover_simpler("workforce", transport=transport)

        self.assertEqual(called, [])
        self.assertEqual(packet["records"], [])
        run = packet["run"]
        self.assertFalse(run["complete"])
        self.assertFalse(run["auth_configured"])
        self.assertEqual(run["adapter_version"], "0.4.1")
        self.assertEqual(run["status"], "api_key_missing")
        self.assertEqual(run["fallback_recommended"], "grants-gov")
        self.assertEqual(run["errors"], [])
        self.assertIn("SIMPLER_GRANTS_API_KEY", run["note"])
        self.assertEqual(run["rate_limits"]["requests_per_minute"], 60)
        self.assertEqual(run["rate_limits"]["requests_per_day"], 10000)

        # Fallback packet ingests cleanly into Store without crashing.
        store = Store(":memory:")
        try:
            self.assertEqual(store.ingest(packet), 0)
            self.assertTrue(store.check()["ok"])
        finally:
            store.close()

    def test_keyed_search_dual_ids_pacing_and_header_redaction(self):
        secret_key = "SIMPLER-SECRET-KEY-999"
        calls = []
        sleeps = []
        clock_ticks = iter([100.0, 100.2, 101.2])

        def transport(payload, key):
            calls.append((payload, key))
            page = payload["pagination"]["page_offset"]
            return {
                "status_code": 200,
                "message": "Success",
                "data": [self._sample_item(page)],
                "pagination_info": {
                    "page_offset": page,
                    "page_size": 1,
                    "total_records": 2,
                    "total_pages": 2,
                },
                "api_key": "ECHOED-SECRET-SHOULD-BE-REDACTED",
            }

        with patch.dict(os.environ, {API_KEY_ENV: secret_key}):
            packet = discover_simpler(
                "workforce",
                limit=2,
                page_size=1,
                transport=transport,
                sleep_fn=sleeps.append,
                clock_fn=lambda: next(clock_ticks),
            )

        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], secret_key)
        self.assertEqual(
            calls[0][0]["pagination"],
            {
                "page_offset": 1,
                "page_size": 1,
                "sort_order": [
                    {"order_by": "opportunity_id", "sort_direction": "descending"}
                ],
            },
        )
        self.assertNotIn("order_by", calls[0][0]["pagination"])
        self.assertNotIn("sort_direction", calls[0][0]["pagination"])
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.8, places=5)
        self.assertEqual(packet["run"]["pacing_sleeps"], 1)
        self.assertTrue(packet["run"]["complete"])
        self.assertTrue(packet["run"]["auth_configured"])
        self.assertEqual(packet["run"]["status"], "ok")
        self.assertEqual(len(packet["records"]), 2)

        serialized = json.dumps(packet)
        self.assertNotIn(secret_key, serialized)
        self.assertNotIn("ECHOED-SECRET-SHOULD-BE-REDACTED", serialized)

        first = packet["records"][0]
        normalize(first)
        self.assertEqual(first["source_id"], "simpler-grants")
        self.assertEqual(first["cycle_id"], "00000000-0000-4000-8000-000000000001")
        meta = first["metadata"]
        self.assertEqual(meta["simpler_opportunity_id"], "00000000-0000-4000-8000-000000000001")
        self.assertEqual(meta["legacy_opportunity_id"], "356701")
        self.assertEqual(meta["grants_gov_id"], "356701")
        self.assertEqual(meta["grants_gov_url"], "https://www.grants.gov/search-results-detail/356701")
        self.assertTrue(meta["is_confirmed_grant"])

        store = Store(":memory:")
        try:
            self.assertEqual(store.ingest(packet), 2)
            self.assertTrue(store.check()["ok"])
            found = search(store.export(), "readiness training", status="open")
            self.assertEqual(found["matched_count"], 2)
        finally:
            store.close()

    def test_post_sends_x_api_key_and_handles_http_429(self):
        headers = Message()
        headers["Retry-After"] = "42"

        def raise_429(req, timeout):
            self.assertEqual(req.get_header("X-api-key"), "TEST-KEY-123")
            self.assertEqual(req.full_url, "https://api.simpler.grants.gov/v1/opportunities/search")
            raise HTTPError(req.full_url, 429, "Too Many Requests TEST-KEY-123", headers, None)

        opener = _FakeOpener(raise_429)
        with patch("grant_engine.simpler_grants.build_opener", return_value=opener):
            with self.assertRaises(RateLimitError) as ctx:
                simpler_post({"query": "workforce"}, "TEST-KEY-123")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.retry_after_seconds, 42)
        self.assertNotIn("TEST-KEY-123", str(ctx.exception))

    def test_discover_surfaces_429_rate_limit_cleanly_without_secret_leak(self):
        secret = "SUPER-SECRET-SIMPLER-KEY"

        def rate_limited(payload, key):
            raise RateLimitError(retry_after_seconds=60)

        packet = discover_simpler("workforce", api_key=secret, transport=rate_limited)
        run = packet["run"]
        self.assertFalse(run["complete"])
        self.assertEqual(run["status"], "rate_limited")
        self.assertEqual(run["errors"][0]["code"], "rate_limited")
        self.assertEqual(run["errors"][0]["http_status"], 429)
        self.assertEqual(run["errors"][0]["retry_after_seconds"], 60)
        self.assertNotIn(secret, json.dumps(packet))

    def test_post_rejects_crlf_in_api_key(self):
        with self.assertRaises(ValueError):
            simpler_post({"query": "workforce"}, "bad\r\nX-Injected: 1")

    def test_discover_enforces_query_max_length_350(self):
        self.assertEqual(MAX_QUERY_LENGTH, 350)
        called = []

        def transport(payload, key):
            called.append(payload)
            return {
                "data": [],
                "pagination_info": {
                    "page_offset": 1,
                    "page_size": 25,
                    "total_records": 0,
                    "total_pages": 0,
                },
            }

        with self.assertRaises(ValueError):
            discover_simpler("a" * 351, api_key="VALID-KEY", transport=transport)
        self.assertEqual(called, [])

        or_query = " | ".join(
            [
                "workforce training",
                "apprenticeship reimbursement",
                "small business manufacturing",
                "rural broadband infrastructure",
                "clean energy microgrid",
                "community college equipment",
            ]
        )
        self.assertGreater(len(or_query), 100)
        self.assertLessEqual(len(or_query), 350)
        packet_or = discover_simpler(or_query, api_key="VALID-KEY", transport=transport)
        self.assertEqual(packet_or["run"]["status"], "empty")
        self.assertEqual(called[-1]["query"], or_query)

        packet_max = discover_simpler("  " + "a" * 350 + "  ", api_key="VALID-KEY", transport=transport)
        self.assertEqual(packet_max["run"]["status"], "empty")
        self.assertEqual(called[-1]["query"], "a" * 350)
        self.assertEqual(len(called), 2)

    def test_discover_classifies_4xx_invalid_request_vs_outage_and_closes_http_error(self):
        for status_code, expected_status, expected_unavailable in (
            (400, "invalid_request", False),
            (422, "invalid_request", False),
            (401, "auth_error", False),
            (403, "auth_error", False),
            (404, "source_unavailable", True),
            (408, "source_unavailable", True),
            (503, "source_unavailable", True),
        ):
            with self.subTest(status_code=status_code):
                err = _TrackedHTTPError(
                    "https://api.simpler.grants.gov/v1/opportunities/search",
                    status_code,
                    "err",
                    Message(),
                    None,
                )

                def fail(payload, key, exc=err):
                    raise exc

                packet = discover_simpler("workforce", api_key="VALID-KEY", transport=fail)
                self.assertTrue(err.closed)
                self.assertEqual(packet["run"]["status"], expected_status)
                self.assertEqual(packet["run"]["source_unavailable"], expected_unavailable)
                self.assertEqual(packet["run"]["errors"][0]["code"], expected_status)
                self.assertEqual(packet["run"]["errors"][0]["http_status"], status_code)

    def test_post_closes_http_error_on_429_and_500(self):
        headers = Message()
        headers["Retry-After"] = "15"
        err_429 = _TrackedHTTPError("https://api.simpler.grants.gov/v1/opportunities/search", 429, "limit", headers, None)
        opener_429 = _FakeOpener(lambda req, timeout: (_ for _ in ()).throw(err_429))
        with patch("grant_engine.simpler_grants.build_opener", return_value=opener_429):
            with self.assertRaises(RateLimitError):
                simpler_post({"query": "workforce"}, "TEST-KEY-123")
        self.assertTrue(err_429.closed)

        err_500 = _TrackedHTTPError("https://api.simpler.grants.gov/v1/opportunities/search", 500, "err", Message(), None)
        opener_500 = _FakeOpener(lambda req, timeout: (_ for _ in ()).throw(err_500))
        with patch("grant_engine.simpler_grants.build_opener", return_value=opener_500):
            with self.assertRaises(HTTPError):
                simpler_post({"query": "workforce"}, "TEST-KEY-123")
        self.assertTrue(err_500.closed)

    def test_retry_after_and_min_interval_reject_non_finite_and_unbounded(self):
        self.assertIsNone(_parse_retry_after({"Retry-After": "9" * 400}))
        self.assertIsNone(_parse_retry_after({"Retry-After": "86401"}))
        self.assertEqual(_parse_retry_after({"Retry-After": "86400"}), 86400)
        self.assertEqual(_parse_retry_after({"Retry-After": "1.5"}), 1.5)

        for bad_interval in (float("nan"), float("inf"), float("-inf"), -0.1, 60.1, True):
            with self.subTest(bad_interval=bad_interval), self.assertRaises(ValueError):
                discover_simpler("workforce", min_interval=bad_interval)

    def test_invalid_ascii_api_key_reports_auth_error_upfront_and_null_title_falls_back(self):
        called = []
        for bad_key in ("bad\x07key", "bad\u201cquote\u201d", "bad key with spaces"):
            with self.subTest(bad_key=repr(bad_key)):
                with self.assertRaises(ValueError):
                    simpler_post({"query": "workforce"}, bad_key)
                packet = discover_simpler("workforce", api_key=bad_key, transport=lambda p, k: called.append((p, k)))
                self.assertEqual(called, [])
                self.assertEqual(packet["run"]["status"], "auth_error")
                self.assertEqual(packet["run"]["adapter_version"], "0.4.1")
                self.assertFalse(packet["run"]["source_unavailable"])
                self.assertEqual(packet["run"]["errors"][0]["code"], "auth_error")
                self.assertNotIn(bad_key, json.dumps(packet))

        item_with_num = self._sample_item(1)
        item_with_num["opportunity_title"] = None
        item_no_num = self._sample_item(2)
        item_no_num["opportunity_title"] = None
        item_no_num["opportunity_number"] = None
        item_with_num["purpose_statement"] = "Solar microgrid resilience"
        item_with_num["tagline"] = "Clean power initiative"
        item_with_num["summary"]["applicant_eligibility_description"] = "Rural tribal cooperatives eligible"
        item_with_num["summary"]["applicant_types"] = ["tribal_governments"]

        def transport(payload, key):
            return {
                "data": [item_with_num, item_no_num],
                "pagination_info": {
                    "page_offset": 1,
                    "page_size": 2,
                    "total_records": 2,
                    "total_pages": 1,
                },
            }

        packet = discover_simpler("microgrid", limit=2, page_size=2, api_key="VALID-KEY", transport=transport)
        self.assertEqual(packet["run"]["status"], "ok")
        self.assertEqual(packet["records"][0]["title"], "DOL-ETA-2026-001")
        self.assertEqual(
            packet["records"][1]["title"],
            "Untitled opportunity (00000000-0000-4000-8000-000000000002)",
        )

        store = Store(":memory:")
        try:
            store.ingest(packet)
            for term in ("tribal", "cooperatives", "microgrid", "initiative"):
                with self.subTest(term=term):
                    found = search(store.export(), term)
                    self.assertEqual(found["matched_count"], 1)
        finally:
            store.close()


class CommonGrantsOutageHardeningTests(unittest.TestCase):
    def test_empty_feed_is_distinct_from_source_unavailable(self):
        def empty_feed(url):
            return {
                "items": [],
                "paginationInfo": {"page": 1, "pageSize": 25, "totalItems": 0, "totalPages": 0},
            }

        packet = discover_common("https://pa.api.cg.a6lab.ai", "commongrants-pa", transport=empty_feed)
        run = packet["run"]
        self.assertTrue(run["complete"])
        self.assertFalse(run["source_unavailable"])
        self.assertEqual(run["status"], "empty")
        self.assertEqual(run["hit_count"], 0)
        self.assertEqual(run["records_returned"], 0)
        self.assertEqual(run["errors"], [])

    def test_http_503_and_network_error_mark_source_unavailable(self):
        def http_503(url):
            raise HTTPError(url, 503, "Service Unavailable SECRET", Message(), None)

        def network_down(url):
            raise URLError("DNS resolution failed SECRET")

        for label, fn in (("http_503", http_503), ("url_error", network_down)):
            with self.subTest(label=label):
                packet = discover_common("https://pa.api.cg.a6lab.ai", "commongrants-pa", transport=fn)
                run = packet["run"]
                self.assertFalse(run["complete"])
                self.assertTrue(run["source_unavailable"])
                self.assertEqual(run["status"], "source_unavailable")
                self.assertIsNone(run["hit_count"])
                self.assertEqual(run["records_returned"], 0)
                self.assertEqual(run["errors"][0]["code"], "source_unavailable")
                self.assertNotIn("SECRET", json.dumps(packet))
                if label == "http_503":
                    self.assertEqual(run["errors"][0]["http_status"], 503)

                rendered = report({"records": [], "runs": [run]})
                self.assertIn("status=source_unavailable", rendered)

    def test_http_error_closed_deterministically(self):
        err = _TrackedHTTPError("https://pa.api.cg.a6lab.ai/common-grants/opportunities", 503, "down", Message(), None)
        packet = discover_common("https://pa.api.cg.a6lab.ai", "commongrants-pa", transport=lambda u: (_ for _ in ()).throw(err))
        self.assertTrue(err.closed)
        self.assertEqual(packet["run"]["status"], "source_unavailable")


class CLIV04IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)

    def invoke(self, *arguments):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main([str(arg) for arg in arguments])
            except SystemExit as exc:
                code = exc.code
        return code, stdout.getvalue(), stderr.getvalue()

    def test_cli_discover_simpler_grants_keyless_fallback_exits_zero(self):
        out = self.root / "simpler-fallback.json"
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(API_KEY_ENV, None)
            code, stdout, stderr = self.invoke(
                "discover", "simpler-grants", "--query", "workforce", "--output", out
            )
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        packet = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(packet["run"]["status"], "api_key_missing")
        self.assertFalse(packet["run"]["auth_configured"])

    def test_cli_discover_usaspending_writes_historical_awards(self):
        out = self.root / "awards.json"
        sample_resp = {
            "results": [
                {
                    "Award ID": "A-1",
                    "Recipient Name": "METRO TECH",
                    "Award Amount": 100000.0,
                    "Description": "Manufacturing grant",
                    "Start Date": "2025-01-01",
                    "End Date": "2026-01-01",
                    "Awarding Agency": "Department of Commerce",
                    "Award Type": "Project Grant (B)",
                    "CFDA Number": "11.611",
                    "generated_internal_id": "ASST_NON_A1_1300",
                }
            ],
            "page_metadata": {"page": 1, "hasNext": False},
        }
        with patch("grant_engine.usaspending.post", return_value=sample_resp):
            code, stdout, stderr = self.invoke(
                "discover", "usaspending", "--query", "manufacturing", "--state", "OH", "--output", out
            )
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        packet = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(packet["records"][0]["record_type"], "historical_award")
        self.assertEqual(packet["records"][0]["metadata"]["recipient"], "METRO TECH")

    def test_cli_discover_common_grants_outage_exits_2_with_source_unavailable(self):
        out = self.root / "pa-outage.json"
        with patch("grant_engine.common_grants.get", side_effect=URLError("down")):
            code, stdout, stderr = self.invoke(
                "discover",
                "common-grants",
                "--base-url",
                "https://pa.api.cg.a6lab.ai",
                "--source-id",
                "commongrants-pa",
                "--output",
                out,
            )
        self.assertEqual((code, stdout, stderr), (2, "", ""))
        packet = json.loads(out.read_text(encoding="utf-8"))
        self.assertTrue(packet["run"]["source_unavailable"])
        self.assertEqual(packet["run"]["status"], "source_unavailable")

    def test_cli_discover_rejects_unsupported_adapter_flags(self):
        out = self.root / "rejected.json"
        cases = (
            ("discover", "grants-gov", "--query", "workforce", "--state", "PA", "--output", out),
            ("discover", "grants-gov", "--query", "workforce", "--start-date", "2025-01-01", "--output", out),
            ("discover", "grants-gov", "--query", "workforce", "--base-url", "https://pa.api.cg.a6lab.ai", "--output", out),
            ("discover", "simpler-grants", "--query", "workforce", "--state", "PA", "--output", out),
            ("discover", "simpler-grants", "--query", "workforce", "--end-date", "2025-12-31", "--output", out),
            ("discover", "simpler-grants", "--query", "workforce", "--source-id", "commongrants-pa", "--output", out),
            ("discover", "usaspending", "--query", "workforce", "--base-url", "https://pa.api.cg.a6lab.ai", "--output", out),
            ("discover", "usaspending", "--query", "workforce", "--source-id", "commongrants-pa", "--output", out),
            (
                "discover", "common-grants",
                "--base-url", "https://pa.api.cg.a6lab.ai",
                "--source-id", "commongrants-pa",
                "--state", "PA",
                "--output", out,
            ),
            (
                "discover", "common-grants",
                "--base-url", "https://pa.api.cg.a6lab.ai",
                "--source-id", "commongrants-pa",
                "--start-date", "2025-01-01",
                "--output", out,
            ),
        )
        for cmd in cases:
            with self.subTest(cmd=cmd):
                code, stdout, stderr = self.invoke(*cmd)
                self.assertEqual(code, 2)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.strip())
                self.assertFalse(out.exists())

    def test_cli_doctor_accepts_offline_flag(self):
        code, stdout, stderr = self.invoke("doctor", "--offline")
        self.assertEqual((code, stderr), (0, ""))
        payload = json.loads(stdout)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["network_tested"])


class SecurityAndReleaseRegressionTests(unittest.TestCase):
    def test_json_emitters_reject_nan_and_infinity(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    canonical({"value": bad})
                with self.assertRaises(ValueError):
                    cli_write({"value": bad})

    def test_public_only_redacts_header_style_sensitive_keys(self):
        raw = {
            "X-API-Key": "secret-1",
            "X-SGG-Token": "secret-2",
            "X-SGG-Internal-Token": "secret-3",
            "X-Auth": "secret-4",
            "client_secret": "secret-5",
            "auth_token": "secret-6",
            "api_token": "secret-7",
            "safe": "ok",
        }
        cleaned = public_only(raw, redact=True)
        self.assertEqual(cleaned, {"safe": "ok"})
        with self.assertRaises(ValueError):
            public_only({"X-API-Key": "secret-1"}, redact=False)

    def test_version_matches_repo_version_with_module_marker(self):
        expected = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        self.assertTrue((ROOT / ".legends-module").is_file())
        self.assertEqual(grant_engine.__version__, expected)

    def test_banner_json_and_check_release_forbidden_path_patterns(self):
        spec = importlib.util.spec_from_file_location("check_release", ROOT / "scripts" / "check_release.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        banner_text = (ROOT / "assets" / "banner.json").read_text(encoding="utf-8")
        banner_doc = json.loads(banner_text)
        self.assertEqual(banner_doc.get("output_dir"), "assets")
        for pat in module.FORBIDDEN_TEXT_PATTERNS:
            self.assertIsNone(pat.search(banner_text), pat.pattern)

        samples = [
            "C:" + "\\" + "Users" + "\\" + "alice" + "\\tmp",
            "C:" + "\\\\" + "Users" + "\\\\" + "alice" + "\\\\tmp",
            "C:" + "/Users/" + "alice/tmp",
            "/ho" + "me/alice/work",
            "E:" + "\\" + "emp" + "ire\\inbox",
            "E:" + "\\\\" + "emp" + "ire\\\\inbox",
            "E:" + "/" + "emp" + "ire/inbox",
            "/mnt/e/" + "emp" + "ire/inbox",
        ]
        for sample in samples:
            with self.subTest(sample=sample):
                self.assertTrue(any(pat.search(sample) for pat in module.FORBIDDEN_TEXT_PATTERNS))


class RoutesManifestTests(unittest.TestCase):
    def test_routes_json_covers_all_commands_sources_auth_and_zero_cost(self):
        routes_path = ROOT / "routes.json"
        self.assertTrue(routes_path.is_file())
        doc = json.loads(routes_path.read_text(encoding="utf-8"))
        version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()

        self.assertEqual(doc["schema"], "legends.routes/v1")
        self.assertEqual(doc["module"], "legends-grant")
        self.assertEqual(doc["version"], version)

        commands = {entry["command"] for entry in doc["routes"]}
        expected_commands = {
            "doctor",
            "sources",
            "plan",
            "discover grants-gov",
            "discover simpler-grants",
            "discover usaspending",
            "discover common-grants",
            "ingest",
            "search",
            "report",
            "export",
            "check",
            "replay",
            "changes",
            "collect-document",
            "verify-documents",
            "review",
            "proposal init",
            "proposal scaffold",
            "proposal check",
            "proposal render",
        }
        self.assertTrue(expected_commands <= commands, expected_commands - commands)

        for entry in doc["routes"]:
            self.assertIn(entry["auth"], {"none_offline", "keyless", "SIMPLER_GRANTS_API_KEY"})
            self.assertIn(entry["cost_tag"], {"$0_offline", "$0_public_api"})

        by_cmd = {entry["command"]: entry for entry in doc["routes"]}
        self.assertEqual(by_cmd["discover usaspending"]["auth"], "keyless")
        self.assertEqual(by_cmd["discover usaspending"]["cost_tag"], "$0_public_api")
        self.assertEqual(by_cmd["discover simpler-grants"]["auth"], "SIMPLER_GRANTS_API_KEY")
        self.assertEqual(by_cmd["discover simpler-grants"]["cost_tag"], "$0_public_api")
        self.assertEqual(by_cmd["discover grants-gov"]["auth"], "keyless")
        self.assertEqual(by_cmd["discover common-grants"]["auth"], "keyless")

        sources = {src["source_id"]: src for src in doc["data_sources"]}
        self.assertTrue(
            {"us-sources-registry", "grants-gov", "simpler-grants", "usaspending", "commongrants-ca", "commongrants-pa", "commongrants-wa", "commongrants-md", "public-document-https"}
            <= set(sources)
        )
        self.assertEqual(sources["simpler-grants"]["auth"], "SIMPLER_GRANTS_API_KEY")
        self.assertEqual(sources["usaspending"]["auth"], "keyless")
        self.assertEqual(sources["usaspending"]["record_type"], "historical_award")


if __name__ == "__main__":
    unittest.main()
