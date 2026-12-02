"""Hermetic unit tests for v0.4.0 adapters, outage classification, and routes.json."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from grant_engine.__main__ import main
from grant_engine.common_grants import discover as discover_common
from grant_engine.core import Store, normalize, report
from grant_engine.search import search
from grant_engine.simpler_grants import (
    API_KEY_ENV,
    NoRedirect as SimplerNoRedirect,
    RateLimitError,
    discover as discover_simpler,
    post as simpler_post,
)
from grant_engine.usaspending import (
    NoRedirect as UsaSpendingNoRedirect,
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
