# Changelog

All notable changes to `legends-grant` will be documented here.

## 0.4.1 - 2026-12-19

- Updated the optional PDF extra from `pypdf>=6,<7` to `pypdf>=7.4.2,<8` so `.[pdf]` installs the hardened pypdf 7.x line with parser-level work, memory, and size bounds from 7.0.0 through 7.4.2 (object streams, xref streams, inline images, ASCIIHexDecode, page labels, embedded files, indexed color spaces, `/ToUnicode` cmap work limits, named-destination and outline limits, `EncodedStreamObject`/XObject memory retention fixes, and `ASCII85Decode` memory bounds including the 7.4.2 upper-limit fix). These parser bounds reinforce the existing 15 s, 200-page, and 2M-character isolated worker caps on untrusted downloaded PDFs.
- Added real-parser PDF tests (`tests/test_pdf_real_parser.py`) driving the isolated `grant_engine.documents` worker with generated fixtures: text extraction, ASCII85Decode stream extraction, blank page (OCR required), RC4-encrypted refusal, the 200/201-page limit, the 2M-character text limit, malformed or truncated PDFs, and an end-to-end `collect_document` run. Skipped when the optional `pdf` extra is not installed; verified against pypdf 7.4.2.
- Raised the `simpler-grants` search query length ceiling from `100` to `350` characters (`MAX_QUERY_LENGTH = 350`) to match upstream `HHS/simpler-grants-gov` `2026.12.09-1` (`PR #13531`) for multi-term `|` OR queries.
- Promoted `summary.close_date_description` to `metadata.close_date_description_raw` on `simpler-grants` records so textual deadlines (such as "see notice") surface when `close_date` is null, while preserving the raw upstream item losslessly. Bumped the `simpler-grants` adapter version to `0.4.1`.
- Documented that Simpler.Grants.gov automatically disables API keys after 30 days without use (surfacing as `auth_error`; rotate the key and fall back to keyless `grants-gov` in the meantime).

## 0.4.0 - 2026-12-02

- Added keyless USAspending API v2 historical-award adapter (`grant_engine/usaspending.py`, `discover usaspending`) targeting `POST https://api.usaspending.gov/api/v2/search/spending_by_award/` with strict HTTPS/host/NoRedirect/timeout/10 MB guards and typed `historical_award` evidence records (recipient, award amount, agency, CFDA/assistance listing, period) so proposals can cite real past federal awards without confusing them with open competitions.
- Added Simpler.Grants.gov REST v1 adapter (`grant_engine/simpler_grants.py`, `discover simpler-grants`) targeting `POST https://api.simpler.grants.gov/v1/opportunities/search` when `SIMPLER_GRANTS_API_KEY` is set, enforcing `60 req/min` / `10,000 req/day` pacing, HTTP 429 structured reporting, strict header redaction, dual-ID storage (`simpler_opportunity_id` + `legacy_opportunity_id` / `grants_gov_id`), and a graceful keyless fallback (`status: "api_key_missing"`) when the key is unset.
- Hardened prototype CommonGrants feeds (`grant_engine/common_grants.py`) to clearly distinguish `source_unavailable` network/HTTP outages from genuine `0 opportunities found` (`status: "empty"`) responses in `discover` output, and added `public_url` validation before feed requests.
- Added machine-readable `routes.json` at the repository root cataloging every CLI command, data source, auth requirement (`none_offline`, `keyless`, `SIMPLER_GRANTS_API_KEY`), and `$0` public-API cost tag.
- Updated `grant_engine/data/us-sources.json` (7 structured-discovery sources across 4 adapters within the 115-source, 56-jurisdiction registry), `grant_engine/__init__.py` (prefer checkout `VERSION` over stale editable metadata), `docs/COVERAGE.md`, `docs/AGENT-RECIPE.md`, `docs/SOURCE-RESEARCH.md`, `docs/RUNTIME.md`, `docs/GRANT-RECIPE.md`, `AGENTS.md`, `CITATION.cff`, and `README.md`. Retained the verified safe `pypdf>=6,<7` optional PDF bound.
- Synced `.legends-router-pin` (`ff90a8bd2348`) and vendored `skills/cto-legends/SKILL.md` with LF line endings.

## 0.3.5 - 2026-11-22

- Sync vendored `cto-legends` router skill pin (`69ddc4f68faa`), enforce LF line endings via `.gitattributes`, and standardize release artifact checksums.

## 0.3.4 - 2026-11-21

- Added `scripts/render_cards.py` and rendered the 7 outlined Legends Font `r1` SVG design cards under `assets/cards/r1/` (`slot-1-agent-handoff.svg`, `slot-2-three-pillars.svg`, `slot-3-plain-english-chains.svg`, `slot-4-grant-architecture.svg`, `slot-5-adhoc-vs-grant.svg`, `slot-7-message-avalon-reset.svg`, and `slot-collection-star-shrine.svg`), removing the duplicate `assets/collection-star-shrine.svg`.
- Rewrote `README.md` to the evergreen CTO Legends architecture and operator documentation standard with collapsible `<details>` reference drawers, plain english operator chains, and two-chamber public SQLite ledger vs private fact review documentation.
- Updated `scripts/check_release.py` and `MANIFEST.in` to enforce evergreen `README.md` checks and package `assets/cards/r1/*.svg` and `scripts/*.py` in source distributions.

## 0.3.3 - 2026-11-11

- Enforced ancestor-chain symlink refusal (`refuse_symlink`) and explicit `--overwrite` protection (`open(..., "x")`) across all CLI file inputs, outputs, `--db`, `--registry`, and `collect-document` / `verify-documents` bundle directories and artifacts (`CWE-59`, `CWE-73`, EDR Law 2).
- Hardened `collect-document` SSRF validation (`public_url` and `_addresses` in `grant_engine/documents.py`) against IPv6 NAT64 (`64:ff9b::/96`, `64:ff9b:1::/48`), 6to4 (`2002::/16`), Teredo (`2001::/32`), IPv4-mapped IPv6 addresses, and reserved IANA ranges (`CWE-918`), and capped HTML/text link inventories at `MAX_INVENTORIED_LINKS = 2000`.
- Sanitized untrusted external fields (`title`, `url`, `program_id`, `cycle_id`, `feed_url`, budget table cells, and funder prompts) against raw HTML tags and Markdown pipe/newline injection in `Store.report()` and `render_package()` (`CWE-79`, `CWE-1236`).
- Synchronized `docs/AGENT-RECIPE.md`, `AGENTS.md`, `docs/GRANT-RECIPE.md`, `README.md`, `SECURITY.md`, `MANIFEST.in`, `pyproject.toml`, `.github/workflows/runtime.yml` (`pip>=26.2.2`), and `scripts/check_release.py` to Gold Standard parity.

## 0.3.2 - 2026-11-05

- Added `AGENTS.md`, `docs/AGENT-RECIPE.md`, `THIRD_PARTY_NOTICES.md`, `assets/manifest.json`, and `scripts/check_release.py` Gold Standard static release gate.
- Documented explicit EDR and Security Guardrails across `AGENTS.md`, `docs/AGENT-RECIPE.md`, and `docs/GRANT-RECIPE.md`, and removed legacy `bin/lg-selftest.sh` wrapper.
- Expanded `.github/workflows/runtime.yml` and `.github/workflows/contract.yml` to run across Ubuntu, Windows, and macOS with 40-character SHA action pins and explicit `contents: read` permissions.

## 0.3.1 - 2026-11-04

- Replace inline `python -c` and hidden-window subprocess flags in `grant_engine/documents.py` PDF extraction with a standard module entry point (`python -m grant_engine.documents`) and captured `stderr=PIPE` while preserving the 15-second timeout and 200-page / 2-million-character parser bounds.

## 0.3.0 - 2026-10-03

- Add a proposal-writing workflow from funder questions and supplied facts through
  narrative drafting, rubric review, revision, budget and attachment preparation.
- Add offline proposal scaffold, check and Markdown render commands, with separate
  applicant facts, explicit evidence references and mechanical constraint checks.
- Preserve historical facts, estimates and commitments as distinct evidence types;
  substantive claim support and writing quality remain agent or human review.
- Add synthetic nonacademic examples, adversarial tests and an independent
  draft-review-revision exercise. These do not measure award success.
- Credit the grant-writing and academic-editing projects consulted for methods;
  no upstream prompt pack or hosted writing service is bundled.

## 0.2.1 - 2026-10-02

- Add prominent README credits for upstream feed operators, design references,
  federal data and the optional PDF dependency, with explicit reuse boundaries.
- Include repository, documentation, issues and release links in package metadata.
- Documentation and packaging only; discovery and qualification behavior is unchanged.

## 0.2.0 - 2026-10-02

- Replaces federal-first routing with applicant/project-led nationwide discovery.
- Adds a researched 115-source registry spanning all 50 states, DC and five
  territories, plus national and third-party discovery routes.
- Adds standard-library Python source planning, bounded Grants.gov and four
  CommonGrants feed consumers, immutable public evidence and replay/check tools.
- Documents source provenance, mixed funding instruments, GitHub reuse, access
  limits and the remaining qualification/monitoring/application build plan.
- Adds bounded public document collection, content hashes, HTML/text extraction,
  optional PDF extraction, attachment link inventory and bundle verification.
- Adds local evidence search, source/status/freshness labels and snapshot comparison.
- Adds explicit reviewed-rule evaluation against separate private applicant facts;
  missing evidence, incomplete inventories and unresolved conflicts block a positive review.
- Packages the registry and CLI for use outside a source checkout, with offline
  readiness checks, adversarial tests and Windows/Linux CI.
- No automatic grant submissions, paid-provider dependencies, exhaustive coverage
  or autonomous eligibility extraction. See the verification and battle-test reports.

## 0.1.0 - 2026-09-25

Router-native reset: de-skillified to the single `cto-legends` router
skill (vendored pinned copy at `skills/cto-legends/SKILL.md`), root
`SKILL.md` moved to `docs/GRANT-RECIPE.md` with skill frontmatter
removed, `VERSION` set to `0.1.0`, contract CI added. No capability
change: federal no-key lanes verified live 2026-09-24.
