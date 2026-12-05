# Contributing to SixSentences

Thank you for improving open, inspectable research software. Focused bug fixes,
tests, documentation, accessibility improvements, and well-bounded features are
welcome across the engine, API, web application, browser extension, macOS
Companion, and self-hosting stack.

All participation follows the [Code of Conduct](CODE_OF_CONDUCT.md). Report
vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

## Choose the right starting point

Small fixes can go directly to a pull request. Start with an issue or discussion
for any new public API, database migration, serialized format, dependency,
external service, research-method claim, or substantial UI behavior.

The community edition includes the complete research application and its
reference deployment. These remain out of scope:

- payments, plans, subscriptions, checkout, and hosted-service administration;
- the separately deployed marketing website and commercial operations;
- browser-store publishing, signing identities, and packaged downloads;
- production credentials, configuration, telemetry, backups, or incident data;
- customer or participant data and non-redistributable research material; and
- provider accounts or credentials operated by SixSentences.

Provider-neutral interfaces, self-hosting controls, and operator-supplied
integrations are in scope when their privacy, cost, failure, and data-egress
boundaries are explicit.

## Claim an issue before you build it

Two people finishing the same issue means one pull request is closed unmerged,
so say out loud that you are starting. Comment `/claim` — on its own, as the
whole comment — on any open, unclaimed issue:

```text
/claim
```

Automation assigns you, adds the `claimed` label, and replies with the three
contribution gates. Comment `/unclaim` to hand it back; nobody minds, and it is
far better than a claim that quietly goes nowhere.

Three rules keep the backlog honest:

- One claim per issue. If someone already holds it, pick another one — or say in
  the thread what you would do differently, which is worth discussing either way.
- At most three open claims per person, so no single contributor parks the
  backlog.
- A claim expires after 14 days without activity and the issue reopens to
  everyone. Any comment, or a pull request referencing the issue, resets that
  clock, and you can always take an expired claim straight back.

Claiming is not required for a small fix you have already written, and it is not
a promise. It is a courtesy to the next person reading the issue list.

Issues labelled [`good first issue`](https://github.com/SomnaiseResearch/sixsentences/labels/good%20first%20issue)
are scoped to be finishable without knowing the rest of the system, and each one
names the files to change and how to check the result.

## Workflow

`main` is the only long-lived branch and always holds reviewed, release-ready
history. Create a short-lived branch such as `fix/interview-retention` or
`feat/ris-import` from `main` and open the pull request back to `main`. Delete
it after the merge. Releases are tagged from reviewed `main` commits.

Nothing reaches `main` unreviewed: it requires a pull request, the full check
suite, code scanning, DCO sign-off, CLA acceptance, signed commits, and linear
history.

Keep each pull request focused. Use Conventional Commit subjects where
practical: `feat:`, `fix:`, `docs:`, `refactor:`, `test:`, or `chore:`. Do not
mix dependency refreshes or unrelated refactoring into a behavioral change.

## Local setup and checks

Use the committed lockfiles. Supported runtimes are Python 3.12–3.14, Node.js
22.9 or newer, Xcode 16.4 / Swift 5.10 or newer, `uv`, npm, and Docker Compose
2.33.1 or newer. Companion CI also pins Xcode 26.1.1 to cover SpeechAnalyzer.

### Research engine

```console
uv sync --frozen --group dev
uv run ruff check .
uv run ruff format --check .
uv run mypy src/sixsentences
uv run pytest -q
uv build
```

### Application API and worker

```console
uv sync --project services/api --frozen --extra dev
uv run --project services/api ruff check services/api/src services/api/scripts services/api/tests
uv run --project services/api mypy services/api/src
uv run --project services/api pytest services/api/tests
uv run --project services/api python services/api/scripts/audit_community_export.py services/api
uv run --project services/api python services/api/scripts/check_web_contracts.py --require-complete
```

`COMMUNITY_EXPORT_MANIFEST.json` binds every file under `services/api/` to its
digest, so any change there — including a dependency bump that rewrites
`uv.lock` — has to rewrite the manifest too, or the audit fails with the path it
did not recognise:

```console
uv run --project services/api python services/api/scripts/audit_community_export.py services/api --refresh-manifest
```

The refresh runs every other gate first and rewrites the manifest only once they
pass, so it records a tree that already holds the source boundary; it can never
approve one that does not. It prints exactly which entries it added, changed or
removed.

### Web application

```console
cd apps/web
npm ci
npm run typecheck
npm run test:security
npm run test:ui
npm run build
```

### Browser extension

```console
cd apps/browser-extension
npm ci
npm test
APP_ORIGIN=https://research.example.org \
API_ORIGIN=https://research.example.org/api \
node scripts/build.mjs --out /tmp/sixsentences-extension
```

Use synthetic origins and fixtures. Changes to capture permissions, pairing,
credential storage, URL sanitization, or PDF transfer require focused security
tests and an explicit review of the generated manifest.

### macOS Companion

```console
bash apps/companion-macos/Scripts/audit-community-source.sh
swift package resolve --package-path apps/companion-macos
git diff --exit-code -- apps/companion-macos/Package.resolved
swift test --package-path apps/companion-macos --disable-sandbox
swift build --package-path apps/companion-macos --configuration release --disable-sandbox
```

Native changes must keep the deployment origin explicit, preserve local-only
Apple Speech, test `/interviews/live/*` and `/companion/paper-chats/*`, and
document local retention and deletion. Pull-request checks use no Developer ID,
notarization, or Sparkle signing secret.

### Self-hosting definition

```console
bash deploy/community/test.sh
bash deploy/community/init-env.sh --local --output /tmp/sixsentences-contribution.env
bash deploy/community/preflight.sh /tmp/sixsentences-contribution.env
```

Use synthetic data only. Never add `.env` files, keys, tokens, database dumps,
logs, user exports, production screenshots, private prompts, full-text articles,
or other material whose redistribution rights are unclear.

## Engineering standards

- Keep code, comments, commits, and public documentation in English.
- Add Python type hints and docstrings to public classes and functions.
- Preserve strict TypeScript, accessible names, keyboard behavior, and clear
  loading, error, and empty states.
- Set deterministic seeds for tests that use randomness; use `42` by default.
- Document important tensor dimensions, for example `# x: (B, S, D)`.
- Keep network calls, cost limits, data retention, and provider egress explicit.
- Surface methodological assumptions and limits. Do not imply that software
  establishes completeness, causality, compliance, or scientific validity.
- Add a migration and rollback note for persistent-schema changes.

## Pull-request evidence

A pull request should state:

- the problem and chosen behavior;
- affected components and public contracts;
- exact validation commands and results;
- migration, rollback, or compatibility impact;
- privacy, security, accessibility, data-license, and network implications; and
- screenshots or a short recording for material UI changes, using synthetic
  content only.

Passing automation is required but does not replace review. Changes affecting
authentication, tenancy, participant data, external providers, uploads,
retention, deletion, or release automation receive an explicit security and
privacy review.

## Your first pull request

Three requirements apply to every contribution. Automation reports each one, and
none of them can be added by a maintainer on your behalf:

```console
# once per machine: sign your commits with your own key (SSH shown)
git config commit.gpgsign true
git config gpg.format ssh
git config user.signingkey ~/.ssh/id_ed25519.pub

# every commit: your own Developer Certificate of Origin sign-off
git commit -s -m "fix: describe the change"
```

Then post this exact sentence as a standalone comment on the pull request:

```text
I have read and agree to the SixSentences CLA v1.0.
```

If the comment is missing, the pull request receives one automatic reminder with
the same sentence; the `CLA / acceptance` status is re-evaluated as soon as you
post it. The sections below explain why each requirement exists.

## DCO and contributor agreement

SixSentences requires both the [Developer Certificate of Origin 1.1](DCO) and
the repository's [Contributor License Agreement](CLA.md). Sign every commit
with your own public Git identity:

```console
git commit -s -m "fix: describe the change"
```

The resulting `Signed-off-by` trailer certifies that you may submit the work
under the project license. Every author and declared co-author must add their
own matching sign-off; maintainers and automation must not invent one for
someone else. GitHub's private `noreply` address is acceptable. A protected
default-branch verifier reads contribution commits only as Git objects and
publishes the result against the exact pull-request head commit.

For every pull request, its author must also read `CLA.md` and post the exact
acceptance sentence as a standalone PR comment. A repository-local workflow
binds that public acceptance to the exact head commit; no external CLA
application or separately stored token is used.

The CLA is the PR author's individual statement and does not bind other commit
authors or co-authors. Those contributors' own DCO sign-offs provide the
Apache-2.0 inbound license; the project does not treat their work as separately
relicensable merely because somebody else opened the pull request.

Review and merge authority is described in [GOVERNANCE.md](GOVERNANCE.md).
