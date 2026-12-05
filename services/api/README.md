# SixSentences Community Server

This directory is the self-hosted API and worker service for the complete
SixSentences research workspace. It includes research discovery, libraries,
Writer, surveys, interviews and voice, agents, figures, datasets, repository
analysis, authentication, transactional mail and durable workers.

Commercial checkout, subscriptions, billing, waitlist operations, platform
administration and the hosted operator's deployment evidence are deliberately
outside this source tree. Every community workspace receives the same complete
capability profile; local resource and provider-spend limits remain as safety rails.

## Quickstart

Requirements: the public SixSentences monorepo with `sixsentences-engine` at
`0.2.0a4`, Docker with Compose v2, and `openssl` for local secret generation.

From `services/api`:

1. Run `./scripts/init-env.sh` once. It creates a mode-0600 `.env` without printing secrets.
2. Run `docker compose build && docker compose up -d postgres`.
3. Run the fresh community migration with `docker compose run --rm migrate`.
4. Bootstrap the first tenant owner interactively:
   `docker compose run --rm api six-community auth create-owner --email you@example.org --org "My Lab"`.
5. Start the application with `docker compose up -d api worker`, then wait for
   both services to become healthy in `docker compose ps`.
6. Sign in through the included community web client configured for
   `http://localhost:8000`. The API schema is at `http://localhost:8000/docs`.

Local corpus search is optional. After reviewing the metadata provider settings,
build its first corpus with
`docker compose run --rm api six-community corpus sync --profile micro`.
This retrieves scholarly metadata; the core workspace starts without that
download. Corpus-dependent searches remain unavailable until a corpus exists.
Readiness still requires healthy database, storage, queue and background workers.

Self-signup is off by default. `create-owner` prompts twice for the password on a
hidden terminal, creates only a tenant-scoped `owner`, and never prints a password,
session token or API key. Additional members can then be managed inside the workspace.

Provider keys are optional. Features that require a provider stay unavailable until
both a key and the corresponding data-processing acknowledgement are configured.
Public spoken interviews additionally require `SIX_PUBLIC_SPOKEN_INTERVIEWS_ENABLED=true`.
The image includes the pinned Tectonic/SyncTeX and ffmpeg/ffprobe toolchains used
by Writer compilation and interview media processing.

Before production use, read [OPERATIONS.md](OPERATIONS.md). In particular, back
up the PostgreSQL database, `/data`, `/privacy`, and the encrypted runtime secret
copy as distinct recovery inputs. After any data restore, the newest independently
held erasure ledger must be verified and replayed before API traffic resumes.

## Layout

The HTTP layer lives in `src/sixsentences_server/api/`, one package per service:

| Package | Serves |
| --- | --- |
| `identity` | sign-in, registration, setup, 2FA, API keys, members, webhooks, projects, device pairing |
| `library` | documents, annotations, translations, enrichments, citations, shares, web sources, imports, reference connectors, Browser Capture content |
| `review` | systematic review runs, protocols, screening, extraction, evidence, exports, living reviews, public run shares |
| `assistant` | run chat, agent turns, Companion paper chats, the model catalog, MCP |
| `writing` | manuscripts, templates, sources, chat and edits, compile, collaboration, public review links, knowledge pages |
| `datahub` | datasets, figures, analyses, repository connections and analyses |
| `studies` | surveys, interviews, voice studies, Live Companion, participant routes |
| `platform` | health, usage estimates, the public API contract, account export and erasure |

Each route module exposes `build_router(ctx)`; a package's `ROUTERS` and
`INSTALLERS` list what it serves. `api/services.py` assembles one service or all
of them, and `api/app.py` is the all-in-one application. Helpers that more than one
service uses are in `api/shared/`, grouped by topic. Background tasks live in each
service's `jobs.py` and are registered by name in `sixsentences_server/jobs.py`.

Tests that replace a dependency of the API layer use `patch_api` from
`tests/api_seams.py`, which patches the name in every API module that holds it.

## Development

Use Python 3.12 and install `requirements-dev.lock` in an isolated environment.
Then run:

```text
ruff check .
ruff format --check .
mypy src
alembic upgrade head
pytest
python scripts/check_web_contracts.py --require-complete
python scripts/audit_community_export.py
```

A change under `services/api/` — a dependency bump included — has to rewrite the
manifest that binds these files to their digests:

```text
python scripts/audit_community_export.py --refresh-manifest
```

It runs every other gate first and only then records the tree, printing which
entries it added, changed or removed.

The generated `SOURCE_EXPORT_MANIFEST.json` binds every copied source file to the
pinned private source commit. `COMMUNITY_EXPORT_MANIFEST.json` binds the final,
sanitized service files. The export scripts refuse an unexpected commit or a
non-empty output directory. The machine-readable
[`contracts/community-parity.json`](contracts/community-parity.json) reconstructs
the exact Core-to-Community route boundary and pins both the central 336-route
web contract and all 351 transports declared in `apps/web/src/lib/api.ts`.

Personal pinboard notes are available through the session-only `/auth/pinboard`
endpoint. They belong to their creator, including within a shared workspace, are
included only in that person's export, and are removed by personal or workspace
erasure. They are not sent to model providers as implicit context. The frontend
supports revision-bound saves and explicit conflict resolution.

The additive `20260928_0003` migration creates `personal_pinboards` after
`20260919_0002`. Run the normal migration service before starting the updated
API. It does not modify existing research records. Downgrading to
`20260919_0002` drops only the new notes table and therefore loses its notes;
export or back up those notes before any deliberate downgrade. The historical
source-export manifest remains unchanged; the parity contract records these two
new routes as additions to that baseline.
