# Changelog

All notable changes to the SixSentences open-source project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and the project follows [Semantic Versioning](https://semver.org/) with PEP 440
equivalents for Python package metadata.

## [Unreleased]

### Added

- First-run setup in the browser. A local workspace without any account opens on
  `/setup`, where the first owner is created and signed in. `GET /auth/setup` reports
  whether an account is still needed; `POST /auth/setup` creates it only while the
  deployment has no account at all, only when `SIX_DEPLOYMENT_MODE=local`, and under a
  PostgreSQL advisory lock so two browsers cannot both claim the workspace. TLS
  deployments keep creating the first owner with `six-community auth create-owner`.
- `GET /auth/signup-status`, which the sign-in and registration pages already polled.
  Without it `/register` reported registration as closed even with `SIX_SELF_SIGNUP=true`.
- Say when a workspace has no AI model instead of asking to try again. Quick answers,
  chat and writing help without a configured Gemini route now explain that the operator
  has to set one up, the model catalog reports `ai_available`, the composer links the
  setup guide, failed quick answers log the missing settings, and `doctor` lists
  `AI models` first among the providers. A configured deployment keeps the temporary
  "try again" message for provider outages.
- `make up` offers to store a Gemini API key for a local workspace. The key is read
  without echo, requires an explicit confirmation of the data processing, and is written
  into the mode-0600 environment file without appearing in output or process arguments.

### Changed

- Split the 35,000-line `services/api/src/sixsentences_server/api/app.py` into one
  package per service (`identity`, `library`, `review`, `assistant`, `writing`,
  `datahub`, `studies`, `platform`) with 56 route modules and topic modules for the
  helpers that several services share. Paths, methods and handlers are unchanged:
  the route contract digest is identical and each of the 405 operations resolves to
  the same handler in the same order. Background tasks are registered by name with
  the module that owns them, and tests patch API dependencies with
  `tests/api_seams.py`. Seven helpers that nothing referenced were removed.
- Set the web client in the typefaces of the hosted SixSentences app: Geist Sans for
  interface text, Geist Mono for code and labels, and Instrument Serif for display
  headings, in place of the system fonts and Georgia. Both families are OFL-1.1 and
  bundled at build time from the `geist` package and `public/fonts`, so `next build`
  needs no network access. The `font-serif` utility, used by 28 dialog and survey
  titles, now resolves to Instrument Serif as well.
- Set the covers and headings of the run and interview PDF reports in Instrument Serif
  instead of the built-in Times faces. The web image now ships `public/`, which the
  reports load the font files from; before, the image copied only the server bundle
  and static assets.
- Rework the settings dialog after the hosted app's layout: a profile card with role,
  language and sign-out; appearance cards; a workspace card with the member count and
  the server's health; a guided two-factor setup with QR code and a recovery-code sheet
  to copy or download; API key scope cards with creation, use and expiry dates; separate
  Zotero and Citavi cards with one card per connected library; webhook event chips; and
  a danger zone whose "delete all chats" is offered to owners only. The hosted billing,
  plan and usage parts are not included.

### Fixed

- Verify releases against `SomnaiseResearch/sixsentences`. The release bundle check still
  expected the image source and release repository of the old `SixSentences` organization,
  while the workflows label and publish under the renamed one, so the next release would
  have failed verification. Repository, badge, citation, package, governance and issue links
  point at the renamed organization as well, so they no longer depend on GitHub's redirect
  from a name that someone else could register.
- Keep the API test suite offline. Upload, paper chat, agent tool and voice relay tests
  sent real requests to OpenAlex, arXiv and the Gemini API from every run, waited through
  provider retries and depended on the providers' answers. An autouse fixture now refuses
  every request that would leave the machine with HTTP 403, which the code under test
  already handles as a provider refusal; the suite runs about a third faster.
- Pull the released images from `ghcr.io/somnaiseresearch`, where they moved when the
  GitHub organization was renamed. The old `ghcr.io/sixsentences` path now answers
  "denied", so the upgrade rehearsal failed for every pull request. The digests are
  unchanged; CI, the release workflows, the baseline contract and the documentation
  now name the new path.
- Make `make up` work on a fresh checkout. The api, worker and migrate services
  each built the same `sixsentences-community-api:local` image, and current Compose
  releases build them in parallel and fail with "image already exists". Only the api
  service builds the image now; worker and migrate run the image it produced.
- Keep a local workspace on this machine and let its single user in directly.
  `init-env.sh --local` writes `SIX_BIND_ADDRESS=127.0.0.1`, which the proxy's
  published ports now honor, and `SIX_ENFORCE_LEGAL_ACCEPTANCE=false`, because the
  only person signing in is the operator. The preflight refuses a non-loopback bind
  address in local mode. TLS deployments keep listening on every interface and keep
  the acceptance gate; existing environment files behave as before.
- Signing out now revokes the session on the server. The web app cleared its token
  but never called `POST /auth/logout`, so the token stayed valid until it expired.
- Give the voice-relay tests ten seconds, named `HANG_GUARD_SECONDS`, to see the relay
  finish instead of one or two. The cancellation tests cancel the relay and then wait
  for its shielded cleanup, which on a runner at half speed took longer than the second
  they allowed and failed a pull request that did not touch the relay (#152). None of
  these waits measures latency: the relay's own deadlines are the limits each test
  passes in, and those are unchanged.
- Report how old the cached Retraction Watch data is. `load_retractions()` returns the
  retracted DOIs with the time the cache was written, so a "no retractions found" can be
  told apart from one checked against a six-month-old copy: `describe()` gives
  "retraction data downloaded 2026-03-02 (195 days ago)" and adds a note past 30 days.
  A missing cache reads as missing, not as an empty list. Age never fails the check, so
  it keeps working offline.
- Explain a refused XLSX workbook in terms of the file and say what to do about it,
  instead of naming OOXML parts: a damaged workbook is to be saved again from Excel or
  LibreOffice, and a first worksheet kept in another file is to be copied in as values.
  Workbooks whose cells link to other workbooks were never refused; they import the
  values the links last showed, and a test now pins that.
- Accept uploaded PDFs that carry only an owner password, as publisher PDFs that
  restrict printing or copying usually do: they open with the empty user password
  and their text is extracted. A PDF that needs a password to open is still
  refused, no other password is tried, and page limits and page-tree checks still
  apply. A file whose content this server cannot decrypt (AES without a pypdf
  crypto backend) is refused as encrypted instead of as structurally invalid.
- Distinguish voice-provider disconnects, failed handshakes and refused redirects
  from internal relay failures with fixed operator diagnostics. Public session-end
  reasons, settlement and the no-redirect credential boundary remain unchanged.
- Extract article HTML with the HTML parser instead of the weak JATS/XML
  heuristic, preserving explicit XML and entity protections. Missing-MIME
  HTML roots now yield text sidecars without changing PDF landing-page policy;
  known HTML parser input errors fail closed without keeping partial text.
- Resolve complete legacy arXiv identifiers from explicit labels and canonical
  links in uploaded PDFs. Preserve label priority, remove supported legacy
  subject-class/version decorations, and reject truncated or malformed tokens
  before metadata lookup. Modern IDs remain supported; extraction is not proof
  of historical validity or article availability.
- Preserve parenthesized DOI suffixes when resolving uploaded PDFs, including
  suffix text after a closing parenthesis. Do not resolve an identifier prefix
  cut off by the bounded metadata scan. Contextual prose-wrapper handling remains
  a candidate-extraction heuristic, not full DOI validation.
- Keep files dropped in the Data Hub import dialog staged until confirmation;
  modal drops no longer trigger the page's immediate import action. Direct
  page and dataset-card imports remain available when no dialog is open.
- Preserve library search results matched by the server against authors, DOI,
  abstracts and grouped source metadata, while retaining collection filters
  and sorting in the web client.
- Accept a recovery code when turning off two-factor authentication. The code field
  kept digits only, so `XXXX-XXXX-XXXX-XXXX` recovery codes could not be entered.
  Settings can now also replace the recovery codes.
- Offer only the Member and Owner roles when adding a team member; the API always
  rejected the Reviewer role the form offered.
- Show revoked API keys as revoked instead of under "Active keys", where revoking them
  again failed.
- Give Citavi connections an import for new project exports and RIS, BibTeX and EndNote
  downloads instead of a Sync button that the API always refused.
- Close the confirmation after an integration is removed; it stayed open.
- Show members that webhooks are owner-only instead of "No webhooks configured", which
  hid the refused request.

### Security

- Ship the web runtime image without npm, npx, Yarn and Corepack. The standalone
  server only needs node, and the npm bundled with `node:22-alpine` carried
  `cross-spawn` 7.0.6 (CVE-2026-137199, critical), which failed the image scan for
  every pull request. The build stages keep their package managers, and the lockfile
  now resolves `cross-spawn` 7.1.2 for the build tooling.

- Lock certifi 2026.10.19 and Pillow 13.0.0, past GHSA-6q48-6c7w-9gw2 (certifi bundled emSign
  root certificates that were compromised) and CVE-2026-112403 (Pillow). Both failed the
  dependency and container scans for every change.

## [0.2.0-alpha.4] - 2026-10-01

### Fixed

- Orchestrate source and image evidence in one release workflow: prepare and
  validate the complete draft inventory before publishing the immutable release.
  This addresses #185 without overwriting images, clobbering assets or disabling
  release protection. Application logic and migrations are unchanged.
- Update the API's runtime PDF parser from pypdf 6.18.1 to 6.19.0 for three
  denial-of-service advisories. The specific vulnerable features are not used
  by the current API, but it processes untrusted PDFs. No other canonical
  third-party dependency versions change; see the dated dependency triage.
- Preserve the published alpha.3 source/Python release and its successful image
  builds, scans and isolated drill. GitHub rejected its later image-evidence
  upload because the release was already immutable; those assets remain absent.
  Alpha.4 must pass its own complete publication and verification gates.

## [0.2.0-alpha.3] - 2026-10-01

### Fixed

- Accept BuildKit's exact SLSA v1 provenance format when validating published
  container evidence, while preserving strict schema, digest, OCI source/tag
  and runtime-receipt checks. No application behavior, migration or third-party
  dependency version changes are included.
- Keep the published alpha.2 source release and Python artifacts valid and
  unchanged. Its image builds, scans and isolated drill passed, but provenance
  metadata validation prevented image-evidence publication; existing image tags
  are not overwritten. Alpha.3 uses new immutable tags and requires fresh evidence.

## [0.2.0-alpha.2] - 2026-10-01

### Added

- Persistent pinboard resizing, compact mobile editing and a no-write action
  to recover notes obscured by the composer. Old clients preserve saved sizes;
  downgrade compatibility is documented in the self-hosting guide.
- Required provider-free Compose startup, released-image upgrade and isolated
  restore rehearsal, including authenticated post-backup account-erasure replay
  and pre-upgrade snapshot rollback under the pinned prior API. Published image
  SBOM/provenance/checksum receipts require the same runtime checks by digest.

- A personal research pinboard on the workspace homepage: coloured notes, cards
  and circles with editable text, draggable or keyboard-controlled positions,
  responsive layouts and revision-bound autosave. Notes are creator-private,
  participate in account export/erasure, and are never implicit AI context.
  Self-hosted upgrades add the `20260928_0003` database migration; see the API
  README for its additive upgrade and destructive downgrade boundary.
- `sixsentences --version` and `six-community --version` report the installed
  version of each command-line tool.
- Every `sixsentences` subcommand accepts `--output PATH`. A file receives
  exactly the bytes stdout would have received, and is written only after the
  command succeeds.
- `six-community doctor --json` emits one object per check — `name`, `state` and
  `detail` — as the whole of standard output, so a deployment can be monitored
  rather than read. The exit code is unchanged in both modes.
- `sixsentences query --target central` translates a query for Cochrane CENTRAL,
  as searched in the Cochrane Library Search Manager. Every term carries a field
  label (`:ti,ab,kw` when the query names no field), `NOT` is written between its
  operands, and a literal the Search Manager would read as syntax is refused
  rather than rewritten. A query CENTRAL cannot express still translates for the
  other targets.

### Changed

- Update Next.js to 16.3.8 and repair an embedded Python syntax error in the
  self-hosted erasure-journal restore selector, covered by a compile regression.
- Replace the baseline migration's PostgreSQL-invalid Boolean default `0` with
  `sa.false()`. The alpha.1-schema upgrade rehearsal records this single-literal
  compatibility bootstrap and its original/corrected hashes; it does not
  misrepresent the unmodified historical installer as functional.
- Remove the API/worker readiness cycle during fresh startup and backup/restore.
  The optional literature corpus no longer blocks the wider workspace; actual
  database, storage, queue and live-worker health remain required. The immutable
  prior API receives an explicitly recorded synthetic corpus in upgrade tests;
  the fresh candidate is checked without one.
- Verify and select recovery journals as the ordinary API user, streaming
  host-owned staging bytes into private temporary files instead of inaccessible
  root-only container reads. Shutdown failures now stop restore before state
  replacement; authenticated journal and permission checks remain fail-closed.

- The server package reads its version from the installed distribution metadata
  instead of a second literal in `sixsentences_server/__init__.py`.
- `sixsentences prisma --format svg --output PATH` now ends the file with a
  newline, like every other written result.

### Fixed

- Participant-facing screens now declare the language they are written in: the
  participant information, the talk page, the voice and text interview screens,
  and the terms re-acceptance and privacy-update notices carry `lang="de"` or
  `lang="en"` from the study's or account's language. The document itself stays
  `lang="en"`, so a German screen is no longer read aloud with English
  pronunciation or offered for translation from English.

## [0.2.0-alpha.1] - 2026-09-14

### Added

- A self-hostable FastAPI application service with database migrations,
  background workers, authentication, mail delivery, and the API contracts used
  by the open web workspace.
- Community workflows for projects, literature discovery and review, research
  data, figures, surveys, text and spoken interviews, knowledge, brainstorming,
  and manuscript writing.
- Self-hostable browser-capture and macOS Companion source with deployment-bound
  origins, contract tests, and explicit distribution boundaries.
- Source and tests for the macOS Companion, including local Apple Speech for
  spoken interviews and brainstorming, native paper chat, explicit self-hosted
  origin binding, and account-data purge on disconnect.
- A PostgreSQL, API, worker, web, and Caddy reference deployment with generated
  local secrets, fail-closed preflight validation, backup, restore, and
  authenticated erasure-journal replay.
- Operator-configurable scholarly-metadata, model, web-search, speech, mail, and
  document-parser integrations with explicit processing and budget controls.
- Full application CI, source and configuration security scanning, container
  build validation, and release provenance/SBOM automation.

### Changed

- Reframed the repository from an engine plus inspectable client snapshot into
  the complete SixSentences community application.
- Updated contribution, governance, security, self-hosting, and release policy
  for the full application stack.

### Boundaries

- Billing, checkout, subscriptions, commercial-plan enforcement, hosted-service
  administration, the production deployment, and the marketing website remain
  separately operated and are not included.
- No provider credential, production configuration, customer data, participant
  data, backup, private prompt, proprietary corpus, signed native binary,
  signing identity, notarization credential, or update feed is distributed.

## [0.1.0-alpha.1] - 2026-09-12

### Added

- Boolean query parsing and transparent compilation for DuckDB, OpenAlex,
  PubMed, Scopus, Web of Science, and IEEE Xplore.
- A builder and verifier for caller-owned, checksummed DuckDB/Parquet corpora.
- Conservative DOI deduplication and non-destructive companion-report links.
- Decomposed ranking, citation snowballing, query-expansion validation, and
  capture-frequency coverage estimation.
- Screening calibration, reviewer-overlap assessment, source-quote matching,
  and method profiles.
- Caller-supplied PRISMA flow and PRISMA-S-style search-record rendering.
- Bounded CSV, TSV, JSON, and XLSX import with complete deterministic profiles.
- Typed missingness, descriptive, grouped-summary, Pearson-correlation, and
  DerSimonian-Laird random-effects analysis recipes.
- Typed Python library and command-line interfaces for Python 3.12 and newer.
- A sanitized Next.js research-workspace client covering literature, library,
  projects, data, figures, surveys, interviews, knowledge, brainstorming, and
  manuscript interfaces.
- Typed browser-side API contracts, streaming progress, provenance displays,
  responsive workspace layouts, and focused web-client tests.

### Boundaries

- The web client requires a separately supplied compatible API; the Python
  package is not that API and the release is not a complete self-hosting stack.
- The marketing site, hosted SaaS backend, billing, pricing, administration,
  operations, browser extension, and macOS companion are not included.

### Security

- Distribution boundaries exclude backend and operator code, credentials,
  production artifacts, private configuration, customer data, and proprietary
  datasets.

[Unreleased]: https://github.com/SixSentences/sixsentences/compare/v0.2.0-alpha.4...HEAD
[0.2.0-alpha.4]: https://github.com/SixSentences/sixsentences/releases/tag/v0.2.0-alpha.4
[0.2.0-alpha.3]: https://github.com/SixSentences/sixsentences/releases/tag/v0.2.0-alpha.3
[0.2.0-alpha.2]: https://github.com/SixSentences/sixsentences/releases/tag/v0.2.0-alpha.2
[0.2.0-alpha.1]: https://github.com/SixSentences/sixsentences/releases/tag/v0.2.0-alpha.1
[0.1.0-alpha.1]: https://github.com/SixSentences/sixsentences/releases/tag/v0.1.0-alpha.1
