"""Synthetic tests for repository DCO and release automation."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import io
import json
import plistlib
import subprocess
import sys
import tarfile
import textwrap
import urllib.error
import urllib.request
from datetime import UTC, date, datetime
from email.message import Message
from pathlib import Path
from types import ModuleType

import pytest


def _load_script(name: str) -> ModuleType:
    path = Path(__file__).parents[1] / ".github" / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"repository_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


DCO = _load_script("check_dco")
CLA = _load_script("check_cla")
CLAIM = _load_script("claim_issue")
RELEASE = _load_script("release")
STATUS = _load_script("publish_status")
URI_HISTORY = _load_script("check_history_credential_uris")
REPOSITORY_ROOT = Path(__file__).parents[1]


def _identity(value: str) -> object:
    return DCO.Identity.parse(value)


def test_dco_requires_author_and_every_coauthor_to_sign_off() -> None:
    trailers = DCO.interpret_identity_trailers(
        """feat: synthetic contribution

Co-authored-by: Bob Example <bob@example.com>
Signed-off-by: Alice Example <alice@example.com>
Signed-off-by: Bob Example <bob@example.com>
"""
    )

    errors = DCO.validate_identities(_identity("Alice Example <alice@example.com>"), trailers)

    assert errors == []


def test_dco_rejects_missing_or_mismatched_personal_signoffs() -> None:
    trailers = DCO.interpret_identity_trailers(
        """fix: synthetic contribution

Co-authored-by: Bob Example <bob@example.com>
Signed-off-by: Someone Else <else@example.com>
"""
    )

    errors = DCO.validate_identities(_identity("Alice Example <alice@example.com>"), trailers)

    assert errors == [
        "commit author is not signed off: alice example <alice@example.com>",
        "co-author is not signed off: bob example <bob@example.com>",
    ]


def test_dco_accepts_two_official_noreply_forms_for_the_same_github_login() -> None:
    author = _identity("Lukas Buck <103962359+L4XB@users.noreply.github.com>")
    trailers = DCO.interpret_identity_trailers(
        """fix: synthetic contribution

Signed-off-by: L4XB <L4XB@users.noreply.github.com>
"""
    )

    assert DCO.validate_identities(author, trailers) == []


def test_dco_noreply_alias_never_matches_a_different_github_login() -> None:
    author = _identity("Alice Example <123+alice@users.noreply.github.com>")
    trailers = DCO.interpret_identity_trailers(
        """fix: synthetic contribution

Signed-off-by: Mallory Example <mallory@users.noreply.github.com>
"""
    )

    assert DCO.validate_identities(author, trailers) == [
        "commit author is not signed off: alice example <123+alice@users.noreply.github.com>"
    ]


def test_dco_does_not_relax_matching_for_non_github_email_addresses() -> None:
    author = _identity("Alice Example <alice@example.com>")
    trailers = DCO.interpret_identity_trailers(
        """fix: synthetic contribution

Signed-off-by: Alice Alias <alice@another.example>
"""
    )

    assert DCO.validate_identities(author, trailers) == [
        "commit author is not signed off: alice example <alice@example.com>"
    ]


def test_dco_does_not_accept_a_trailer_like_line_from_the_message_body() -> None:
    trailers = DCO.interpret_identity_trailers(
        """docs: synthetic contribution

The following line is an example, not a footer:
Signed-off-by: Alice Example <alice@example.com>

This final paragraph makes the example part of the body.
"""
    )

    assert trailers.signoffs == ()


def test_dependabot_alias_is_accepted_only_for_a_dependabot_owned_pr() -> None:
    author = _identity("dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>")
    trailers = DCO.interpret_identity_trailers(
        """chore(deps): synthetic update

Signed-off-by: dependabot[bot] <support@github.com>
"""
    )

    assert DCO.validate_identities(author, trailers) != []
    assert (
        DCO.validate_identities(
            author,
            trailers,
            pull_request_author="dependabot[bot]",
        )
        == []
    )


def test_dependabot_owned_pull_request_rejects_human_commits() -> None:
    author = _identity("Alice Example <alice@example.com>")
    trailers = DCO.interpret_identity_trailers(
        """fix: synthetic change

Signed-off-by: Alice Example <alice@example.com>
"""
    )

    assert DCO.validate_identities(
        author,
        trailers,
        pull_request_author="dependabot[bot]",
    ) == ["Dependabot-owned pull requests may contain only Dependabot-authored commits"]


def test_dependabot_metadata_block_accepts_only_exact_trusted_final_footer() -> None:
    author = _identity("dependabot[bot] <49699333+dependabot[bot]@users.noreply.github.com>")
    message = """chore(deps): bump next from 16.3.3 to 16.3.4

Bumps [next](https://github.com/vercel/next.js) from 16.3.3 to 16.3.4.

---
updated-dependencies:
- dependency-name: next
  dependency-version: 16.3.4
  dependency-type: direct:production
  update-type: version-update:semver-patch
...
Signed-off-by: dependabot[bot] <support@github.com>
"""

    assert DCO.interpret_identity_trailers(message).signoffs == ()

    trusted = DCO.interpret_identity_trailers(
        message,
        author=author,
        pull_request_author="dependabot[bot]",
    )
    assert (
        DCO.validate_identities(
            author,
            trusted,
            pull_request_author="dependabot[bot]",
        )
        == []
    )

    wrong_pr = DCO.interpret_identity_trailers(
        message,
        author=author,
        pull_request_author="human-contributor",
    )
    assert wrong_pr.signoffs == ()

    human = _identity("Alice Example <alice@example.com>")
    wrong_author = DCO.interpret_identity_trailers(
        message,
        author=human,
        pull_request_author="dependabot[bot]",
    )
    assert wrong_author.signoffs == ()

    noncanonical = DCO.interpret_identity_trailers(
        message.replace(
            "Signed-off-by: dependabot[bot] <support@github.com>",
            "signed-off-by: dependabot[bot] <support@github.com>",
        ),
        author=author,
        pull_request_author="dependabot[bot]",
    )
    assert noncanonical.signoffs == ()

    not_final = DCO.interpret_identity_trailers(
        message + "unexpected metadata tail\n",
        author=author,
        pull_request_author="dependabot[bot]",
    )
    assert not_final.signoffs == ()


def test_cla_acceptance_requires_the_pull_request_author_and_exact_comment() -> None:
    acceptance = CLA.ACCEPTANCE
    comments = [
        {"user": {"login": "reviewer"}, "body": acceptance},
        {"user": {"login": "contributor"}, "body": f"quoted: {acceptance}"},
        {"user": {"login": "contributor"}, "body": acceptance},
    ]

    assert CLA._accepted(comments, author="contributor") is True
    assert CLA._accepted(comments[:2], author="contributor") is False


def test_workflow_job_environment_avoids_step_only_runner_context() -> None:
    workflows = Path(__file__).parents[1] / ".github" / "workflows"
    invalid: list[str] = []
    for workflow in sorted(workflows.glob("*.yml")):
        in_job_environment = False
        for line_number, line in enumerate(workflow.read_text(encoding="utf-8").splitlines(), 1):
            if line.startswith("    env:"):
                in_job_environment = True
                continue
            if in_job_environment and line.strip() and len(line) - len(line.lstrip()) <= 4:
                in_job_environment = False
            if in_job_environment and "${{ runner." in line:
                invalid.append(f"{workflow.name}:{line_number}")

    assert invalid == []


def test_cla_reminder_is_posted_once_and_never_counts_as_the_acceptance() -> None:
    body = CLA.guidance_body(repository="SomnaiseResearch/sixsentences", cla_sha="a" * 40)

    assert CLA.ACCEPTANCE in body
    assert CLA.GUIDANCE_MARKER in body
    assert "CONTRIBUTING.md" in body
    assert CLA.guidance_is_needed([]) is True
    assert CLA.guidance_is_needed([{"body": body}]) is False
    # The reminder quotes the acceptance sentence. An acceptance is the exact
    # sentence and nothing else, so quoting it must never accept on the author's
    # behalf — not even when the author pastes the reminder back.
    assert not CLA._accepted([{"user": {"login": "ada"}, "body": body}], author="ada")


def test_cla_workflow_reminds_without_ever_checking_out_a_contribution() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "cla.yml").read_text(encoding="utf-8")

    assert "--remind" in workflow
    assert "pull-requests: write" in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "persist-credentials: false" in workflow


def test_companion_reports_its_context_without_starting_a_toolchain_it_does_not_need() -> None:
    """A required context must report on every pull request, macOS or not.

    A job that a path filter *skips* never reports, and a required context that
    never reports blocks a merge forever. The job therefore keeps its name and
    always runs; only its runner and its steps depend on what changed.
    """

    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    companion = workflow.split("\n  companion-macos:\n", maxsplit=1)[1]

    assert "name: macOS Companion (${{ matrix.label }})" in companion
    assert "needs: changes" in companion
    assert (
        "runs-on: ${{ needs.changes.outputs.companion == 'true' && matrix.os || 'ubuntu-24.04' }}"
        in companion
    )
    for step in (
        "Require the pinned Apple toolchain",
        "Verify plist, scripts, source boundary, and API contracts",
        "Test the macOS Companion",
        "Build release source without signing credentials",
    ):
        assert step in companion
    assert companion.count("if: needs.changes.outputs.companion == 'true'") >= 6

    detector = workflow.split("\n  changes:\n", maxsplit=1)[1].split("\n  engine-quality:")[0]
    # The Companion's own audit reads two files outside its directory, so a
    # change to either has to reach the full job.
    for path in (
        "apps/companion-macos/*",
        "THIRD_PARTY_NOTICES.md",
        "docs/assets/sixsentences-mark.svg",
        ".github/workflows/ci.yml",
    ):
        assert path in detector
    # No pull request to compare against means run everything, never skip.
    assert 'if [ -z "${BASE_REF:-}" ]' in detector
    assert 'echo "companion=true" >> "$GITHUB_OUTPUT"' in detector


def test_image_publication_is_bound_to_a_verified_release_tag() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "publish-images.yml").read_text(
        encoding="utf-8"
    )

    assert "\n  workflow_call:\n" in workflow
    assert "workflow_dispatch:" not in workflow
    assert "\npermissions: {}\n" in workflow
    assert "packages: write" in workflow
    assert "environment: community-release" in workflow
    assert "uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" in workflow
    assert "ref: ${{ needs.validate.outputs.sha }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "git verify-tag" in workflow
    assert "git merge-base --is-ancestor" in workflow
    assert 'test "$sha" = "$EXPECTED_RELEASE_SHA"' in workflow
    assert "EXPECTED_RELEASE_SHA: ${{ inputs.release_sha }}" in workflow
    assert '--json isDraft --jq .isDraft)" = true' in workflow
    assert '"$EXPECTED_RELEASE_SHA" =~ ^[0-9a-f]{40}$' in workflow
    assert "--clobber" not in workflow
    for mutation in ("gh release create", "gh release edit", "gh release upload"):
        assert mutation not in workflow


def test_published_web_image_matches_the_generated_local_configuration() -> None:
    """A pulled web image must serve the origin `init-env.sh --local` writes."""

    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "publish-images.yml").read_text(
        encoding="utf-8"
    )
    init_env = (REPOSITORY_ROOT / "deploy" / "community" / "init-env.sh").read_text(
        encoding="utf-8"
    )

    assert "--build-arg NEXT_PUBLIC_APP_URL=http://localhost " in workflow
    assert 'PUBLIC_ORIGIN="http://localhost"' in init_env
    assert "--build-arg NEXT_PUBLIC_TERMS_VERSION=community-operator-v1" in workflow
    assert "SIX_TERMS_VERSION=community-operator-v1" in init_env
    assert "SIX_PRIVACY_VERSION=community-operator-v1" in init_env
    assert "SIX_DPA_VERSION=community-operator-v1" in init_env
    assert "--build-arg SIX_ALLOW_INSECURE_LOCAL_HTTP=true" in workflow


def test_release_publication_requires_the_protected_environment() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    publish_job = workflow.split("\n  publish:\n", maxsplit=1)[1]

    assert "\n    environment: community-release\n" in publish_job
    assert (
        "\n    needs: [validate, build, attest, self-hosting, browser-extension-source, "
        "companion-macos-source, tag-security, preview, images]\n" in publish_job
    )
    assert "ref: ${{ needs.validate.outputs.release-sha }}" in publish_job


def test_the_preview_gate_can_see_the_draft_it_guards() -> None:
    """The gate reads a draft release, which a read-only token cannot see.

    GitHub shows draft releases only to callers with push access. Under
    `contents: read` the job's first call answers "release not found", so the
    gate fails every run it exists to pass — which is exactly how it behaved the
    first time it ever ran. The write scope buys visibility, nothing else.
    """

    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    preview_job = workflow.split("\n  preview:\n", maxsplit=1)[1].split("\n  images:\n")[0]

    assert "\n    permissions:\n      contents: write\n" in preview_job
    # Visibility, not mutation: the job lists the draft and checks one checksum.
    for mutation in ("gh release create", "gh release edit", "gh release upload"):
        assert mutation not in preview_job
    assert "sha256sum --check" in preview_job
    assert "docs/assets/sixsentences-overview.sha256" in preview_job


def test_reusable_images_run_only_after_every_existing_release_gate() -> None:
    workflow = (REPOSITORY_ROOT / ".github/workflows/release.yml").read_text()
    images = workflow.split("\n  images:\n", 1)[1].split("\n  publish:\n", 1)[0]
    assert (
        "needs: [validate, build, attest, self-hosting, browser-extension-source, "
        "companion-macos-source, tag-security, preview]" in images
    )
    assert "uses: ./.github/workflows/publish-images.yml" in images
    assert "tag: ${{ inputs.tag }}" in images
    assert "release_sha: ${{ needs.validate.outputs.release-sha }}" in images
    assert "contents: write" in images and "packages: write" in images
    assert "if:" not in images and "continue-on-error" not in images
    callee = (REPOSITORY_ROOT / ".github/workflows/publish-images.yml").read_text()
    assert "group: release-${{ inputs.tag }}" in workflow
    assert "group: publish-images-${{ inputs.tag }}" in callee
    assert "cancel-in-progress: false" in workflow and "cancel-in-progress: false" in callee
    validation = callee.split("\n  validate:\n", 1)[1].split("\n  images:\n", 1)[0]
    assert "contents: write" in validation  # Draft visibility, not release mutation.
    assert "packages: write" not in validation
    image_job = callee.split("\n  images:\n", 1)[1]
    assert "needs: validate" in image_job
    assert "environment: community-release" in image_job
    assert "contents: read" in image_job and "packages: write" in image_job


@pytest.mark.parametrize(
    "workflow_ref,expected_sha,draft,tag,accepted",
    [
        ("refs/heads/main", "a" * 40, "true", "v0.2.0-alpha.4", True),
        ("refs/heads/feature", "a" * 40, "true", "v0.2.0-alpha.4", False),
        ("refs/heads/main", "b" * 40, "true", "v0.2.0-alpha.4", False),
        ("refs/heads/main", "invalid", "true", "v0.2.0-alpha.4", False),
        ("refs/heads/main", "a" * 40, "false", "v0.2.0-alpha.4", False),
        ("refs/heads/main", "a" * 40, "true", "invalid-tag", False),
    ],
)
def test_reusable_source_guard_fails_before_executing_release_source(
    tmp_path: Path,
    workflow_ref: str,
    expected_sha: str,
    draft: str,
    tag: str,
    accepted: bool,
) -> None:
    """Execute the real guard shell with inert git/gh/python functions, never network tools."""
    workflow = (REPOSITORY_ROOT / ".github/workflows/publish-images.yml").read_text()
    step = workflow.split(
        "- name: Verify signed main ancestor, caller source and release draft\n", 1
    )[1].split("\n  images:\n", 1)[0]
    run = textwrap.dedent(step.split("run: |\n", 1)[1])
    trace = tmp_path / "trace"
    script = (
        r"""
git() {
  printf 'git %s\n' "$1" >> "$TRACE"
  case "$1" in
    rev-parse) printf '%s\n' "$ACTUAL_SHA" ;;
    show) printf '1790000000\n' ;;
  esac
}
gh() { printf 'gh view\n' >> "$TRACE"; printf '%s\n' "$DRAFT_STATE"; }
python() { printf 'validated source\n' >> "$TRACE"; }
"""
        + run
    )
    completed = subprocess.run(
        ["/bin/bash", "-c", script],
        env={
            "PATH": "/usr/bin:/bin",
            "TRACE": str(trace),
            "ACTUAL_SHA": "a" * 40,
            "EXPECTED_RELEASE_SHA": expected_sha,
            "DRAFT_STATE": draft,
            "RELEASE_TAG": tag,
            "WORKFLOW_REF": workflow_ref,
            "GITHUB_WORKSPACE": str(tmp_path),
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(tmp_path / "outputs"),
            "REPOSITORY": "Example/research",
            "OWNER": "Example",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    calls = trace.read_text() if trace.exists() else ""
    assert (completed.returncode == 0) is accepted
    assert ("validated source" in calls) is accepted
    assert ("git worktree" in calls) is accepted
    assert (tmp_path / "outputs").exists() is accepted


def test_one_publisher_verifies_all_bytes_before_immutable_publication() -> None:
    workflow = (REPOSITORY_ROOT / ".github/workflows/release.yml").read_text()
    publish = workflow.split("\n  publish:\n", 1)[1]
    assert "name: community-image-evidence-${{ inputs.tag }}" in publish
    assert "path: image-evidence" in publish
    assert "The draft must contain only sixsentences-overview.gif before publication." in publish
    assert "release_bundle.py verify-local" in publish
    assert '--tag "$RELEASE_TAG" --revision "$RELEASE_SHA" --release-id "$release_id"' in publish
    assert "RELEASE_SHA: ${{ needs.validate.outputs.release-sha }}" in publish
    assert "--json databaseId --jq .databaseId" in publish
    assert "releases/tags/" not in publish  # REST tag lookup cannot resolve an editable draft.
    assert "release_bundle.py verify-remote" in publish
    assert '--repo "$GITHUB_REPOSITORY" --manifest "$RUNNER_TEMP/release-bundle.json"' in publish
    assert (
        publish.index("release_bundle.py verify-local")
        < publish.index("gh release upload")
        < publish.index("release_bundle.py verify-remote")
        < publish.index("gh release edit")
        < publish.index("--draft=false")
    )
    assert publish.count("gh release upload") == 1
    assert publish.count("gh release edit") == 1
    assert "--clobber" not in publish and "continue-on-error" not in publish
    assert "if: always()" not in publish and "|| true" not in publish
    upload = publish.split(
        "- name: Upload the complete artifact set while the release is still a draft\n", 1
    )[1].split("- name:", 1)[0]
    assert "set -euo pipefail" in upload
    assert '--json isDraft --jq .isDraft)" = true' in upload
    assert upload.count("release/") == 4
    assert upload.count("image-evidence/") == 10
    assert "*" not in upload and "sixsentences-overview.gif" not in upload
    assert '"release/sixsentences_engine-${PACKAGE_VERSION}-py3-none-any.whl"' in upload
    assert '"release/sixsentences_engine-${PACKAGE_VERSION}.tar.gz"' in upload
    assert '"release/sixsentences-engine-${PUBLIC_VERSION}.cdx.json"' in upload
    assert "release/SHA256SUMS" in upload


def test_release_dispatch_checks_out_and_verifies_one_explicit_signed_tag() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )

    assert "\n  workflow_dispatch:\n" in workflow
    assert "\n  push:\n" not in workflow
    assert "ref: ${{ inputs.tag }}" not in workflow
    assert "ref: ${{ github.sha }}" in workflow
    assert workflow.count("ref: ${{ needs.validate.outputs.release-sha }}") >= 6
    assert '[[ "$WORKFLOW_REF" != "refs/heads/main" ]]' in workflow
    assert 'git worktree add --detach "$RUNNER_TEMP/release-source" "$release_sha"' in workflow
    assert 'git verify-tag "$RELEASE_TAG"' in workflow
    assert "release-maintainers.allowed_signers" in workflow
    assert "\n  tag-security:\n" in workflow
    assert "\n  preview:\n" in workflow


def test_security_workflow_scans_complete_history_without_provider_calls() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "security.yml").read_text(
        encoding="utf-8"
    )

    assert "trufflesecurity/trufflehog@363923b901c911a9164f50b6c423f47c15372b1c" in workflow
    assert "version: 3.97.4" in workflow
    assert 'base: ""' in workflow
    assert "head: ${{ github.sha }}" in workflow
    assert "--no-verification" in workflow
    assert "--results=verified,unknown,unverified" in workflow
    assert "--exclude-detectors=URI" in workflow
    assert "python .github/scripts/check_history_credential_uris.py" in workflow
    assert "--no-update" not in workflow
    assert "fetch-depth: 0" in workflow


def test_history_uri_scan_allows_only_explicit_reserved_domain_placeholders() -> None:
    unsafe_uri = (
        "https://" + "service-account:live-looking-value" + "@research.example.com/resource"
    )
    patch = f"""__SIX_COMMIT__aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
diff --git a/tests/example.py b/tests/example.py
+++ b/tests/example.py
@@ -0,0 +1,2 @@
+safe = "https://user:password@example.org/resource"
+unsafe = "{unsafe_uri}"
"""

    violations = URI_HISTORY.find_violations(patch)

    assert [violation.label() for violation in violations] == ["aaaaaaaaaaaa:tests/example.py:2"]


def test_history_uri_scan_allows_placeholder_credentials_on_reserved_subdomains() -> None:
    patch = """__SIX_COMMIT__dddddddddddddddddddddddddddddddddddddddd
diff --git a/tests/example.py b/tests/example.py
+++ b/tests/example.py
@@ -0,0 +1 @@
+safe = "redis://user:pass@cache.research.example.org/0"
"""

    assert URI_HISTORY.find_violations(patch) == []


def test_history_uri_scan_never_includes_the_detected_value_in_diagnostics() -> None:
    unsafe_uri = "https://" + "operator:do-not-print-this" + "@internal.example.com/api"
    patch = f"""__SIX_COMMIT__bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
diff --git a/config.txt b/config.txt
+++ b/config.txt
@@ -0,0 +1 @@
+endpoint={unsafe_uri}
"""

    [violation] = URI_HISTORY.find_violations(patch)

    assert violation.label() == "bbbbbbbbbbbb:config.txt:1"
    assert "do-not-print-this" not in violation.label()


@pytest.mark.parametrize(
    "scheme",
    ["postgresql", "postgres", "redis", "rediss", "mongodb", "mongodb+srv", "amqps"],
)
def test_history_uri_scan_covers_non_http_credential_schemes(scheme: str) -> None:
    unsafe_uri = f"{scheme}://" + "operator:do-not-print-this" + "@internal.example.com/data"
    patch = f"""__SIX_COMMIT__cccccccccccccccccccccccccccccccccccccccc
diff --git a/config.txt b/config.txt
+++ b/config.txt
@@ -0,0 +1 @@
+endpoint={unsafe_uri}
"""

    [violation] = URI_HISTORY.find_violations(patch)

    assert violation.label() == "cccccccccccc:config.txt:1"
    assert "do-not-print-this" not in violation.label()


def test_history_uri_scan_baseline_is_bound_to_an_immutable_location() -> None:
    reviewed = URI_HISTORY.Violation(
        commit="1cdbf0f27c764379c81aeb7b3297f7bef9e7213d",
        path="tests/test_repository_automation.py",
        line=304,
    )
    adjacent = URI_HISTORY.Violation(
        commit=reviewed.commit,
        path=reviewed.path,
        line=305,
    )

    assert URI_HISTORY.unreviewed_violations([reviewed, adjacent]) == [adjacent]


def test_cla_status_is_bound_to_the_exact_pull_request_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, object | None]] = []

    def request(
        url: str, *, token: str, method: str = "GET", payload: object | None = None
    ) -> object:
        assert token == "synthetic-token"
        calls.append((url, method, payload))
        return {}

    monkeypatch.setattr(CLA, "_request", request)
    sha = "a" * 40

    CLA._set_status(
        "https://api.github.test",
        token="synthetic-token",
        repository="example/project",
        sha=sha,
        cla_sha="b" * 40,
        state="success",
    )

    assert calls == [
        (
            f"https://api.github.test/repos/example/project/statuses/{sha}",
            "POST",
            {
                "state": "success",
                "context": "CLA / acceptance",
                "description": "Accepted CLA v1.0 by the pull-request author.",
                "target_url": f"https://github.com/example/project/blob/{'b' * 40}/CLA.md",
            },
        )
    ]


def test_cla_exempts_only_the_trusted_dependency_bot() -> None:
    assert frozenset({"dependabot[bot]"}) == CLA.EXEMPT_AUTHORS


def test_cla_acceptance_names_the_exact_agreement_version() -> None:
    assert CLA.CLA_VERSION == "1.0"
    assert CLA.ACCEPTANCE == "I have read and agree to the SixSentences CLA v1.0."


def test_cla_replaces_a_stale_success_with_pending_before_reading_comments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    states: list[str] = []

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    monkeypatch.setattr(CLA, "_pull_request_identity", lambda *args, **kwargs: ("alice", "a" * 40))
    monkeypatch.setattr(
        CLA,
        "_set_status",
        lambda *args, state, **kwargs: states.append(state),
    )

    def unavailable_comments(*args: object, **kwargs: object) -> list[dict[str, object]]:
        assert states == ["pending"]
        raise OSError("synthetic outage")

    monkeypatch.setattr(CLA, "_comments", unavailable_comments)

    result = CLA.main(
        [
            "--repository",
            "example/project",
            "--number",
            "42",
            "--cla-sha",
            "b" * 40,
            "--api-url",
            "https://api.github.test",
        ]
    )

    assert result == 2
    assert states == ["pending"]


def test_the_cla_workflow_queues_its_runs_instead_of_cancelling_them() -> None:
    """Opening a pull request and accepting the CLA are one sequence, not a race.

    `CONTRIBUTING.md` asks the author to post the acceptance sentence on the pull
    request they just opened, so the `issue_comment` event reliably arrives while
    the `pull_request_target` run is still going. Cancelling that run leaves a
    failed check named `Publish CLA status` on a pull request whose required
    `CLA / acceptance` status is green, which is the opposite of informative.

    Queueing is also what keeps the answer correct: each run reads the head
    commit and the comments live, so serialized runs end with the newest state.
    """

    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "cla.yml").read_text(encoding="utf-8")

    assert "concurrency:" in workflow
    assert "cancel-in-progress: false" in workflow
    assert "cancel-in-progress: true" not in workflow


def test_repeated_cla_runs_repeat_the_result_without_repeating_the_reminder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Serialized runs must be idempotent, or queueing would be worse than cancelling."""

    states: list[str] = []
    comments: list[dict[str, object]] = []

    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    monkeypatch.setattr(CLA, "_pull_request_identity", lambda *args, **kwargs: ("alice", "a" * 40))
    monkeypatch.setattr(CLA, "_set_status", lambda *args, state, **kwargs: states.append(state))
    monkeypatch.setattr(CLA, "_comments", lambda *args, **kwargs: list(comments))
    monkeypatch.setattr(
        CLA,
        "_post_guidance",
        lambda *args, **kwargs: comments.append(
            {
                "user": {"login": "six-bot"},
                "body": CLA.guidance_body(repository="example/project", cla_sha="b" * 40),
            }
        ),
    )

    def run() -> None:
        assert (
            CLA.main(
                [
                    "--repository",
                    "example/project",
                    "--number",
                    "42",
                    "--cla-sha",
                    "b" * 40,
                    "--api-url",
                    "https://api.github.test",
                    "--remind",
                ]
            )
            == 0
        )

    # Opening the pull request: nothing accepted yet, so the author is reminded.
    run()
    assert states == ["pending", "failure"]
    assert len(comments) == 1

    # The reminder itself is an event. The queued run must not remind twice.
    run()
    assert states == ["pending", "failure", "pending", "failure"]
    assert len(comments) == 1

    # The author accepts; the next run reads it and publishes the same verdict
    # it would have published had it been the only run.
    comments.append({"user": {"login": "alice"}, "body": CLA.ACCEPTANCE})
    run()
    assert states[-2:] == ["pending", "success"]
    assert len(comments) == 2

    run()
    assert states[-2:] == ["pending", "success"]
    assert len(comments) == 2


def test_trusted_cla_workflow_cannot_be_manually_dispatched() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "cla.yml").read_text(encoding="utf-8")

    assert "pull_request_target:" in workflow
    assert "issue_comment:" in workflow
    assert "workflow_dispatch:" not in workflow
    assert "statuses: write" in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "github.event.pull_request.head.ref" not in workflow
    assert 'cla_source_sha="$(git rev-parse HEAD)"' in workflow


def test_trusted_dco_workflow_treats_contribution_commits_only_as_git_data() -> None:
    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "dco.yml").read_text(encoding="utf-8")

    assert "pull_request_target:" in workflow
    assert "workflow_dispatch:" not in workflow
    assert "statuses: write" in workflow
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "github.event.pull_request.head.ref" not in workflow
    assert workflow.count("uses: actions/checkout@") == 1
    assert 'context "DCO / sign-off"' in workflow
    assert "--filter=blob:none" in workflow


def test_status_publisher_posts_only_the_validated_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}

    class Response:
        status = 201

        def __enter__(self) -> Response:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def urlopen(request: urllib.request.Request, *, timeout: int) -> Response:
        recorded["url"] = request.full_url
        recorded["method"] = request.method
        recorded["payload"] = json.loads(request.data or b"{}")
        recorded["timeout"] = timeout
        return Response()

    monkeypatch.setattr(STATUS.urllib.request, "urlopen", urlopen)
    sha = "a" * 40

    STATUS.publish_status(
        "https://api.github.test",
        token="synthetic-token",
        repository="example/project",
        sha=sha,
        context="DCO / sign-off",
        state="success",
        description="Every commit is signed off.",
        target_url="https://github.com/example/project/blob/main/DCO",
    )

    assert recorded == {
        "url": f"https://api.github.test/repos/example/project/statuses/{sha}",
        "method": "POST",
        "payload": {
            "state": "success",
            "context": "DCO / sign-off",
            "description": "Every commit is signed off.",
            "target_url": "https://github.com/example/project/blob/main/DCO",
        },
        "timeout": 30,
    }


@pytest.mark.parametrize(
    ("package", "public", "tag"),
    [
        ("1.2.3", "1.2.3", "v1.2.3"),
        ("1.2.3a4", "1.2.3-alpha.4", "v1.2.3-alpha.4"),
        ("1.2.3b4", "1.2.3-beta.4", "v1.2.3-beta.4"),
        ("1.2.3rc4", "1.2.3-rc.4", "v1.2.3-rc.4"),
    ],
)
def test_release_version_mapping(package: str, public: str, tag: str) -> None:
    assert RELEASE.release_version(package) == RELEASE.ReleaseVersion(package, public, tag)


@pytest.mark.parametrize("value", ["1.2", "01.2.3", "1.2.3.dev1", "1.2.3+local"])
def test_release_version_mapping_rejects_unsupported_versions(value: str) -> None:
    with pytest.raises(RELEASE.ReleaseValidationError):
        RELEASE.release_version(value)


def _write_release_metadata_tree(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "sixsentences-engine"\nversion = "0.1.0a1"\n',
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "sixsentences-engine"\nversion = "0.1.0a1"\n',
        encoding="utf-8",
    )

    api = tmp_path / "services" / "api"
    api.mkdir(parents=True)
    (api / "pyproject.toml").write_text(
        "\n".join(
            (
                "[project]",
                'name = "sixsentences-community-api"',
                'version = "0.1.0a1"',
                'dependencies = ["sixsentences-engine==0.1.0a1"]',
                "",
            )
        ),
        encoding="utf-8",
    )
    (api / "uv.lock").write_text(
        "\n".join(
            (
                "version = 1",
                "[[package]]",
                'name = "sixsentences-community-api"',
                'version = "0.1.0a1"',
                "[[package]]",
                'name = "sixsentences-engine"',
                'version = "0.1.0a1"',
                "",
            )
        ),
        encoding="utf-8",
    )

    for directory, package_name in (
        ("web", "@sixsentences/web"),
        ("browser-extension", "@sixsentences/browser-extension"),
    ):
        app = tmp_path / "apps" / directory
        app.mkdir(parents=True)
        package = {"name": package_name, "version": "0.1.0-alpha.1"}
        (app / "package.json").write_text(json.dumps(package), encoding="utf-8")
        package_lock = {
            **package,
            "lockfileVersion": 3,
            "packages": {"": package},
        }
        (app / "package-lock.json").write_text(
            json.dumps(package_lock),
            encoding="utf-8",
        )

    companion = tmp_path / "apps" / "companion-macos"
    app_bundle = companion / "AppBundle"
    source = companion / "Sources" / "SixSentencesCompanion"
    app_bundle.mkdir(parents=True)
    source.mkdir(parents=True)
    (app_bundle / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleShortVersionString": "8.4.2",
                "CFBundleVersion": "19",
            }
        )
    )
    (source / "CompanionRelease.swift").write_text(
        "\n".join(
            (
                "enum CompanionApplicationVersion {",
                '    static let release = "8.4.2"',
                '    static let build = "19"',
                "}",
                "",
            )
        ),
        encoding="utf-8",
    )

    (tmp_path / "CITATION.cff").write_text(
        "version: 0.1.0-alpha.1\ndate-released: 2026-09-12\n",
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        "## [0.1.0-alpha.1] - 2026-09-12\n",
        encoding="utf-8",
    )
    notes = tmp_path / "docs" / "releases"
    notes.mkdir(parents=True)
    (notes / "v0.1.0-alpha.1.md").write_text("# Release\n", encoding="utf-8")


def test_release_file_gate_matches_every_component_and_release_file(tmp_path: Path) -> None:
    _write_release_metadata_tree(tmp_path)

    result = RELEASE.validate_files(
        tmp_path,
        tag="v0.1.0-alpha.1",
        commit_date=date(2026, 9, 12),
    )

    assert result.package == "0.1.0a1"


def test_repository_component_versions_are_release_coherent() -> None:
    package_version = RELEASE._read_project_version(REPOSITORY_ROOT / "pyproject.toml")

    RELEASE.validate_component_versions(
        REPOSITORY_ROOT,
        RELEASE.release_version(package_version),
    )


@pytest.mark.parametrize(
    ("relative_path", "old", "new", "error"),
    [
        ("uv.lock", 'version = "0.1.0a1"', 'version = "9.9.9"', "uv.lock"),
        (
            "services/api/pyproject.toml",
            'version = "0.1.0a1"',
            'version = "9.9.9"',
            "project.version",
        ),
        (
            "services/api/pyproject.toml",
            "sixsentences-engine==0.1.0a1",
            "sixsentences-engine>=0.1.0a1",
            "must contain exactly",
        ),
        (
            "services/api/uv.lock",
            'name = "sixsentences-engine"\nversion = "0.1.0a1"',
            'name = "sixsentences-engine"\nversion = "9.9.9"',
            "does not match",
        ),
        (
            "apps/web/package.json",
            '"version": "0.1.0-alpha.1"',
            '"version": "9.9.9"',
            "does not match",
        ),
        (
            "apps/web/package-lock.json",
            '"version": "0.1.0-alpha.1"',
            '"version": "9.9.9"',
            "does not match",
        ),
        (
            "apps/browser-extension/package.json",
            '"version": "0.1.0-alpha.1"',
            '"version": "9.9.9"',
            "does not match",
        ),
        (
            "apps/browser-extension/package-lock.json",
            '"version": "0.1.0-alpha.1"',
            '"version": "9.9.9"',
            "does not match",
        ),
        (
            "CITATION.cff",
            "version: 0.1.0-alpha.1",
            "version: 9.9.9",
            "CITATION.cff version",
        ),
    ],
)
def test_release_file_gate_rejects_component_version_drift(
    tmp_path: Path,
    relative_path: str,
    old: str,
    new: str,
    error: str,
) -> None:
    _write_release_metadata_tree(tmp_path)
    path = tmp_path / relative_path
    contents = path.read_text(encoding="utf-8")
    assert old in contents
    path.write_text(contents.replace(old, new, 1), encoding="utf-8")

    with pytest.raises(RELEASE.ReleaseValidationError, match=error):
        RELEASE.validate_files(
            tmp_path,
            tag="v0.1.0-alpha.1",
            commit_date=date(2026, 9, 12),
        )


@pytest.mark.parametrize(
    ("plist_key", "swift_name", "old_value", "new_value"),
    [
        ("CFBundleShortVersionString", "release", "8.4.2", "8.4.3"),
        ("CFBundleVersion", "build", "19", "20"),
    ],
)
def test_release_file_gate_rejects_companion_internal_version_drift(
    tmp_path: Path,
    plist_key: str,
    swift_name: str,
    old_value: str,
    new_value: str,
) -> None:
    _write_release_metadata_tree(tmp_path)
    swift_path = (
        tmp_path
        / "apps"
        / "companion-macos"
        / "Sources"
        / "SixSentencesCompanion"
        / "CompanionRelease.swift"
    )
    contents = swift_path.read_text(encoding="utf-8")
    contents = contents.replace(
        f'static let {swift_name} = "{old_value}"',
        f'static let {swift_name} = "{new_value}"',
    )
    swift_path.write_text(contents, encoding="utf-8")

    with pytest.raises(RELEASE.ReleaseValidationError, match=plist_key):
        RELEASE.validate_files(
            tmp_path,
            tag="v0.1.0-alpha.1",
            commit_date=date(2026, 9, 12),
        )


def test_checksum_verification_fails_on_changed_or_unlisted_artifacts(tmp_path: Path) -> None:
    artifact = tmp_path / "artifact.whl"
    artifact.write_bytes(b"original")
    digest = hashlib.sha256(b"original").hexdigest()
    (tmp_path / "SHA256SUMS").write_text(f"{digest}  artifact.whl\n", encoding="utf-8")
    RELEASE.verify_checksums(tmp_path)

    artifact.write_bytes(b"changed")
    with pytest.raises(RELEASE.ReleaseValidationError, match="checksum mismatch"):
        RELEASE.verify_checksums(tmp_path)

    artifact.write_bytes(b"original")
    (tmp_path / "unlisted.tar.gz").write_bytes(b"extra")
    with pytest.raises(RELEASE.ReleaseValidationError, match="exactly cover"):
        RELEASE.verify_checksums(tmp_path)


def _write_sdist(path: Path, *, include_lockfile: bool) -> None:
    root = "sixsentences_engine-0.1.0a1"
    metadata = Message()
    metadata["Name"] = "sixsentences-engine"
    metadata["Version"] = "0.1.0a1"
    payloads = {f"{root}/PKG-INFO": metadata.as_bytes()}
    if include_lockfile:
        payloads[f"{root}/uv.lock"] = b"version = 1\n"
    with tarfile.open(path, mode="w:gz") as archive:
        for name, payload in payloads.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            archive.addfile(info, fileobj=io.BytesIO(payload))


def test_sdist_gate_requires_lockfile(tmp_path: Path) -> None:
    archive = tmp_path / "sixsentences_engine-0.1.0a1.tar.gz"
    _write_sdist(archive, include_lockfile=False)

    with pytest.raises(RELEASE.ReleaseValidationError, match="uv.lock"):
        RELEASE._verify_sdist(archive, package_version="0.1.0a1")

    _write_sdist(archive, include_lockfile=True)
    RELEASE._verify_sdist(archive, package_version="0.1.0a1")


def _issue(
    *,
    number: int = 7,
    state: str = "open",
    assignees: tuple[str, ...] = (),
    updated_at: str = "2026-09-14T00:00:00Z",
) -> dict[str, object]:
    return {
        "number": number,
        "state": state,
        "assignees": [{"login": login} for login in assignees],
        "updated_at": updated_at,
    }


def _decide(issue: dict[str, object], *, actor: str, open_claims: tuple[int, ...] = ()) -> object:
    return CLAIM.claim_decision(
        issue, actor=actor, open_claims=list(open_claims), docs_url="https://example.org/c.md"
    )


class _ClaimResponse(io.BytesIO):
    """Synthetic HTTP response with independently declared body length."""

    def __init__(self, body: bytes, *, length: int | None, status: int = 200) -> None:
        super().__init__(body)
        self.length = length
        self.status = status


@pytest.mark.parametrize(
    ("status", "length", "body", "expected"),
    [
        (
            200,
            None,
            b'{"assignees": [{"login": "newcomer"}]}',
            {"assignees": [{"login": "newcomer"}]},
        ),
        (200, 2, b"[]", []),
        (200, 0, b"", None),
        (204, None, b"", None),
        (204, 0, b"", None),
    ],
)
def test_claim_request_parses_unknown_length_json_without_losing_empty_controls(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    length: int | None,
    body: bytes,
    expected: object,
) -> None:
    """Distinguish unknown response length from an explicitly empty response."""

    def urlopen(request: urllib.request.Request, *, timeout: int) -> _ClaimResponse:
        assert request.full_url == "https://api.github.test/repos/example/project/issues/7"
        assert request.method == "GET"
        assert timeout == 30
        return _ClaimResponse(body, status=status, length=length)

    monkeypatch.setattr(CLAIM.urllib.request, "urlopen", urlopen)
    assert (
        CLAIM._request(
            "https://api.github.test/repos/example/project/issues/7", token="synthetic-token"
        )
        == expected
    )


def _claim_http_response(body: bytes, *, chunked: bool) -> http.client.HTTPResponse:
    if chunked:
        headers = b"Transfer-Encoding: chunked\r\n"
        wire_body = (
            f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n" if body else b"0\r\n\r\n"
        )
    else:
        headers = b"Connection: close\r\n"
        wire_body = body
    wire = b"HTTP/1.1 200 OK\r\n" + headers + b"\r\n" + wire_body

    class Socket:
        """Expose an in-memory socket interface without opening a connection."""

        def makefile(self, mode: str) -> io.BytesIO:
            """Return the synthetic HTTP wire data as a buffered stream."""

            return io.BytesIO(wire)

    response = http.client.HTTPResponse(Socket())
    response.begin()
    assert response.length is None
    return response


@pytest.mark.parametrize("chunked", [False, True])
def test_claim_request_parses_real_unknown_length_http_json(
    monkeypatch: pytest.MonkeyPatch, chunked: bool
) -> None:
    """Decode actual chunked and EOF-delimited HTTPResponse objects."""

    response = _claim_http_response(b'{"assignees": [{"login": "newcomer"}]}', chunked=chunked)
    monkeypatch.setattr(CLAIM.urllib.request, "urlopen", lambda *args, **kwargs: response)

    assert CLAIM._request("https://api.github.test/issue", token="synthetic-token") == {
        "assignees": [{"login": "newcomer"}]
    }


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("body", [b"", b"not-json"])
def test_claim_request_unknown_length_invalid_json_fails_closed(
    monkeypatch: pytest.MonkeyPatch, chunked: bool, body: bytes
) -> None:
    """Never treat malformed unknown-length bodies as successful API data."""

    response = _claim_http_response(body, chunked=chunked)
    monkeypatch.setattr(CLAIM.urllib.request, "urlopen", lambda *args, **kwargs: response)

    with pytest.raises(json.JSONDecodeError):
        CLAIM._request("https://api.github.test/issue", token="synthetic-token")


@pytest.mark.parametrize("status", [403, 422])
def test_claim_request_preserves_permission_errors(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Preserve HTTP permission and validation failures without body logging."""

    url = "https://api.github.test/repos/example/project/issues/7/assignees"

    def urlopen(request: urllib.request.Request, *, timeout: int) -> _ClaimResponse:
        raise urllib.error.HTTPError(url, status, "Synthetic failure", Message(), None)

    monkeypatch.setattr(CLAIM.urllib.request, "urlopen", urlopen)
    with pytest.raises(
        ValueError, match=f"POST /repos/example/project/issues/7/assignees.*{status}"
    ):
        CLAIM._request(
            url, token="synthetic-token", method="POST", payload={"assignees": ["newcomer"]}
        )


def _claim_command_args(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setenv("GITHUB_TOKEN", "synthetic-token")
    monkeypatch.setenv("COMMENT_BODY", "/claim")
    monkeypatch.setenv("COMMENT_AUTHOR", "newcomer")
    monkeypatch.setenv("AUTHOR_ASSOCIATION", "NONE")
    return [
        "command",
        "--repository",
        "example/project",
        "--number",
        "7",
        "--api-url",
        "https://api.github.test",
        "--docs-url",
        "https://example.invalid/CONTRIBUTING.md",
    ]


@pytest.mark.parametrize("readback_holders", [(), ("other",), ("newcomer",)])
def test_claim_command_uses_assignment_readback_before_label_or_success(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    readback_holders: tuple[str, ...],
) -> None:
    """Require the separate GET to confirm ownership before publishing a claim."""

    args = _claim_command_args(monkeypatch)
    issue_url = "https://api.github.test/repos/example/project/issues/7"
    calls: list[tuple[str, str, object]] = []
    readbacks = iter([_issue(), _issue(assignees=readback_holders)])
    confirmed = "newcomer" in readback_holders

    def request(url: str, *, token: str, method: str = "GET", payload: object = None) -> object:
        assert token == "synthetic-token"
        calls.append((method, url, payload))
        if method == "GET" and url == issue_url:
            return next(readbacks)
        if method == "GET" and url == (
            "https://api.github.test/repos/example/project/issues"
            "?state=open&assignee=newcomer&labels=claimed&per_page=100"
        ):
            return []
        if method == "POST" and url == issue_url + "/assignees":
            assert payload == {"assignees": ["newcomer"]}
            # Only the GET readback counts, even when it contradicts this POST.
            return _issue(assignees=() if confirmed else ("newcomer",))
        if method == "POST" and url in (issue_url + "/labels", issue_url + "/comments"):
            return {}
        raise AssertionError(f"Unexpected synthetic request: {method} {url}")

    monkeypatch.setattr(CLAIM, "_request", request)
    result = CLAIM.main(args)

    assert [method for method, _, _ in calls[:4]] == ["GET", "GET", "POST", "GET"]
    assert [url for _, url, _ in calls[:4]][::3] == [issue_url, issue_url]
    mutations = [(url, payload) for method, url, payload in calls[4:] if method != "GET"]
    assert mutations[-1][0] == issue_url + "/comments"
    comment = mutations[-1][1]
    assert isinstance(comment, dict)
    output = capsys.readouterr()
    if confirmed:
        assert result == 0
        assert mutations == [
            (issue_url + "/labels", {"labels": ["claimed"]}),
            (
                issue_url + "/comments",
                {
                    "body": CLAIM.claim_granted_body(
                        "newcomer", docs_url="https://example.invalid/CONTRIBUTING.md"
                    )
                },
            ),
        ]
        assert "Assigned to @newcomer" in comment["body"]
        assert "Claimed #7 for newcomer" in output.out
    else:
        assert result == 1
        assert len(mutations) == 1
        assert "could not confirm" in comment["body"].lower()
        assert "Assigned to" not in comment["body"]
        assert "claim counts" not in comment["body"]
        assert "this issue is yours" not in comment["body"]
        assert "Claimed #7" not in output.out
        assert "not confirmed" in output.err


@pytest.mark.parametrize("failed_stage", ["POST", "readback", "label"])
@pytest.mark.parametrize("status", [403, 422])
def test_claim_command_assignment_errors_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failed_stage: str,
    status: int,
) -> None:
    """Fail each API stage without false success or an unsafe assignment rollback."""

    args = _claim_command_args(monkeypatch)
    calls: list[tuple[str, str]] = []
    issue_reads = 0

    def request(url: str, *, token: str, method: str = "GET", payload: object = None) -> object:
        nonlocal issue_reads
        calls.append((method, url))
        if method == "GET" and url.endswith("/issues/7"):
            issue_reads += 1
            if issue_reads == 2 and failed_stage == "readback":
                raise ValueError(f"GitHub API GET /issues/7 returned HTTP {status}")
            return _issue(assignees=("newcomer",) if issue_reads == 2 else ())
        if method == "GET" and "/issues?" in url:
            return []
        if method == "POST" and url.endswith("/assignees"):
            if failed_stage == "POST":
                raise ValueError(f"GitHub API POST /assignees returned HTTP {status}")
            return _issue(assignees=("newcomer",))
        if method == "POST" and url.endswith("/labels") and failed_stage == "label":
            raise ValueError(f"GitHub API POST /labels returned HTTP {status}")
        raise AssertionError(f"Unexpected synthetic request: {method} {url}")

    monkeypatch.setattr(CLAIM, "_request", request)
    assert CLAIM.main(args) == 1
    assert not any(url.endswith("/comments") for _, url in calls)
    assert sum(url.endswith("/labels") for _, url in calls) == (failed_stage == "label")
    # A later label failure must not automatically undo an existing assignment.
    assert not any(method == "DELETE" for method, _ in calls)
    assert issue_reads == (1 if failed_stage == "POST" else 2)
    output = capsys.readouterr()
    assert "Claimed #7" not in output.out
    assert f"HTTP {status}" in output.err


@pytest.mark.parametrize(
    ("holders", "claims", "expected_reply"),
    [
        (("newcomer",), [], "already holds this one"),
        (("other",), [], "already claimed by @other"),
        ((), [1, 2, 3], "limit of 3"),
    ],
)
def test_claim_command_preserves_repeat_ownership_and_three_claim_limit(
    monkeypatch: pytest.MonkeyPatch,
    holders: tuple[str, ...],
    claims: list[int],
    expected_reply: str,
) -> None:
    """Keep ordinary repeat, ownership and limit decisions free of claim writes."""

    args = _claim_command_args(monkeypatch)
    comments: list[str] = []

    def request(url: str, *, token: str, method: str = "GET", payload: object = None) -> object:
        if method == "GET" and url.endswith("/issues/7"):
            return _issue(assignees=holders)
        if method == "GET" and "/issues?" in url:
            return [_issue(number=number, assignees=("newcomer",)) for number in claims]
        if method == "POST" and url.endswith("/comments"):
            assert isinstance(payload, dict)
            comments.append(payload["body"])
            return {}
        raise AssertionError(f"Unexpected claim mutation: {method} {url}")

    monkeypatch.setattr(CLAIM, "_request", request)
    assert CLAIM.main(args) == 0
    assert len(comments) == 1
    assert expected_reply in comments[0]


def test_a_claim_command_has_to_be_the_whole_comment() -> None:
    """Discussing the feature must not trigger it."""

    assert CLAIM.parse_command("/claim") == "/claim"
    assert CLAIM.parse_command("  /CLAIM \n") == "/claim"
    assert CLAIM.parse_command("/unclaim") == "/unclaim"
    assert CLAIM.parse_command("I think /claim is the wrong approach here") is None
    assert CLAIM.parse_command("/claim this whole area of the codebase") is None
    assert CLAIM.parse_command("") is None


def test_an_unheld_open_issue_is_granted_with_the_gates_spelled_out() -> None:
    decision = _decide(_issue(), actor="newcomer")

    assert decision.action == "claim"
    # A newcomer's first pull request fails on these three, so the grant names
    # them rather than assuming the contributing guide was read first.
    assert "git commit -s" in decision.message
    assert "CLA.md" in decision.message
    assert "https://example.org/c.md" in decision.message
    assert "main" in decision.message


def test_an_issue_someone_else_holds_is_not_reassigned() -> None:
    decision = _decide(_issue(assignees=("first",)), actor="second")

    assert decision.action == "reply"
    assert "@first" in decision.message
    # The reply has to leave a way forward, not just a refusal.
    assert "/unclaim" in decision.message
    assert str(CLAIM.STALE_AFTER.days) in decision.message


def test_claiming_twice_is_harmless() -> None:
    decision = _decide(_issue(assignees=("holder",)), actor="holder")

    assert decision.action == "reply"
    assert "already holds this one" in decision.message


def test_a_closed_issue_cannot_be_claimed() -> None:
    decision = _decide(_issue(state="closed"), actor="newcomer")

    assert decision.action == "reply"
    assert "closed" in decision.message


def test_one_person_cannot_park_the_whole_backlog() -> None:
    at_limit = _decide(_issue(number=7), actor="collector", open_claims=(1, 2, 3))

    assert at_limit.action == "reply"
    assert "#1, #2, #3" in at_limit.message

    below_limit = _decide(_issue(number=7), actor="collector", open_claims=(1, 2))
    assert below_limit.action == "claim"


def test_an_issue_does_not_count_against_its_own_claim_limit() -> None:
    """A stale-swept issue being reclaimed must not be blocked by itself."""

    decision = _decide(_issue(number=7), actor="collector", open_claims=(7, 1, 2))

    assert decision.action == "claim"


def test_a_claim_is_released_by_its_holder_or_a_maintainer_only() -> None:
    held = _issue(assignees=("holder",))

    assert CLAIM.release_decision(held, actor="holder", is_maintainer=False).action == "release"
    assert CLAIM.release_decision(held, actor="owner", is_maintainer=True).action == "release"

    stranger = CLAIM.release_decision(held, actor="stranger", is_maintainer=False)
    assert stranger.action == "reply"
    assert "@holder" in stranger.message

    free = CLAIM.release_decision(_issue(), actor="anyone", is_maintainer=False)
    assert free.action == "reply"
    assert "nothing to release" in free.message


def test_a_quiet_claim_expires_and_an_active_one_does_not() -> None:
    now = datetime(2026, 9, 14, tzinfo=UTC)
    quiet = _issue(number=1, assignees=("holder",), updated_at="2026-08-20T00:00:00Z")
    active = _issue(number=2, assignees=("holder",), updated_at="2026-09-13T00:00:00Z")
    # A pull request carrying the label is not an issue claim.
    pull = {**_issue(number=3, assignees=("holder",), updated_at="2026-01-01T00:00:00Z")}
    pull["pull_request"] = {"url": "https://example.invalid/3"}

    assert CLAIM.stale_claims([quiet, active, pull], now=now) == [(1, "holder")]


def test_a_malformed_timestamp_never_releases_a_claim() -> None:
    """Failing to parse a date must not look like a fortnight of silence."""

    now = datetime(2026, 9, 14, tzinfo=UTC)
    broken = _issue(number=1, assignees=("holder",), updated_at="not a date")
    missing = {"number": 2, "state": "open", "assignees": [{"login": "holder"}]}

    assert CLAIM.stale_claims([broken, missing], now=now) == []


def test_the_claim_workflow_never_puts_a_comment_into_a_shell() -> None:
    """The comment body is attacker-controlled text."""

    workflow = (REPOSITORY_ROOT / ".github" / "workflows" / "issue-claims.yml").read_text(
        encoding="utf-8"
    )

    assert "COMMENT_BODY: ${{ github.event.comment.body }}" in workflow
    # Reaching the handler through the environment is the whole mitigation:
    # the body must never be substituted into a run block.
    assert "${{ github.event.comment.body }}" not in workflow.split("run: |", maxsplit=1)[1]
    assert "ref: ${{ github.event.repository.default_branch }}" in workflow
    assert "persist-credentials: false" in workflow
    assert "\npermissions:\n  contents: read\n" in workflow
    assert "issues: write" in workflow
    assert "!github.event.issue.pull_request" in workflow
    assert "concurrency:" in workflow
    assert "cancel-in-progress: false" in workflow
