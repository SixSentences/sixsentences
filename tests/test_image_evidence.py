"""Synthetic validation of digest-bound container release evidence."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "image_evidence", ROOT / ".github/scripts/image_evidence.py"
)
assert SPEC is not None and SPEC.loader is not None
EVIDENCE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(EVIDENCE)


def provenance_fixture(
    *, legacy: bool = False, frontend: str = "dockerfile.v0"
) -> dict[str, object]:
    """Use the observed public v1 shape or BuildKit's documented legacy shape with inert data."""
    # Actual alpha.2 registry predicates have buildDefinition/runDetails and an empty builder ID.
    # Legacy fields: github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md
    request = {"frontend": frontend, "args": {}, "locals": [{"name": "context"}]}
    dependencies = [{"uri": "pkg:docker/example@1", "digest": {"sha256": "d" * 64}}]
    if legacy:
        return {
            "buildType": "https://mobyproject.org/buildkit@v1",
            "builder": {"id": ""},
            "invocation": {
                "configSource": {"entryPoint": "Dockerfile"},
                "parameters": request,
                "environment": {"platform": "linux/amd64"},
            },
            "metadata": {
                "buildStartedOn": "2026-10-01T00:00:00Z",
                "buildFinishedOn": "2026-10-01T00:01:00Z",
            },
            "materials": dependencies,
        }
    return {
        "buildDefinition": {
            "buildType": "https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md",
            "externalParameters": {"configSource": {"path": "Dockerfile"}, "request": request},
            "internalParameters": {"builderPlatform": "linux/amd64"},
            "resolvedDependencies": dependencies,
        },
        "runDetails": {
            "builder": {"id": ""},
            "metadata": {
                "startedOn": "2026-10-01T00:00:00Z",
                "finishedOn": "2026-10-01T00:01:00Z",
                "invocationId": "synthetic-build",
            },
        },
    }


def fixture(
    directory: Path, *, platform_wrapper: bool = False, legacy_provenance: bool = False
) -> None:
    """Create only inert evidence, never a real registry or API credential."""
    references = []
    for kind, digest in (("api", "a" * 64), ("web", "b" * 64)):
        references.append(f"ghcr.io/example/community-{kind}@sha256:{digest}")
        (directory / f"{kind}.build.json").write_text(
            json.dumps({"containerimage.digest": f"sha256:{digest}"})
        )
        (directory / f"{kind}.identity.json").write_text(
            json.dumps(
                {
                    "org.opencontainers.image.revision": "c" * 40,
                    "org.opencontainers.image.version": "v0.2.0-alpha.2",
                }
            )
        )
        sbom = {"SPDX": {"spdxVersion": "SPDX-2.3", "packages": [{"name": "synthetic"}]}}
        provenance = {"SLSA": provenance_fixture(legacy=legacy_provenance)}
        for suffix, value in (("sbom", sbom), ("provenance", provenance)):
            if platform_wrapper:
                value = {"linux/amd64": value}
            (directory / f"{kind}.{suffix}.json").write_text(json.dumps(value))
    (directory / "IMAGE_DIGESTS").write_text("\n".join(references) + "\n")
    (directory / "runtime-rehearsal.json").write_text(
        json.dumps(
            {
                "source_revision": "c" * 40,
                "api_reference": references[0],
                "web_reference": references[1],
                "fresh_start": True,
                "upgrade": True,
                "backup_restore": True,
                "erasure_replay": True,
                "preupgrade_snapshot_rollback": True,
                "synthetic_only": True,
                "synthetic_corpus_bootstrap": True,
                "fresh_candidate_without_corpus": True,
                "baseline_bootstrap": json.loads(
                    (ROOT / "deploy/community/alpha1-baseline-compatibility.json").read_text()
                ),
                "rollback_database_revision": "20260912_0001",
                "rollback_data_lossless": False,
                "schema_downgrade": False,
            }
        )
    )


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_complete_evidence_is_bound_to_revision_without_overwriting(
    tmp_path: Path, wrapped: bool, legacy: bool
) -> None:
    fixture(tmp_path, platform_wrapper=wrapped, legacy_provenance=legacy)
    EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    receipt = json.loads((tmp_path / "images.json").read_text())
    assert receipt["source_revision"] == "c" * 40
    assert receipt["web_origin"] == "http://localhost"
    assert len((tmp_path / "IMAGE_SHA256SUMS").read_text().splitlines()) == 9
    with pytest.raises(FileExistsError):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("frontend", ["dockerfile.v0", "gateway.v0"])
def test_documented_buildkit_shapes_allow_actual_frontends_and_empty_builder_id(
    legacy: bool, frontend: str
) -> None:
    EVIDENCE._validate_buildkit_provenance(provenance_fixture(legacy=legacy, frontend=frontend))


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "build_type",
    [
        None,
        {},
        "",
        "https://example.invalid/buildkit",
        "https://mobyproject.org/buildkit@v10",
        "https://mobyproject.org/buildkit-attacker",
        "https://mobyproject.org/buildkit@v1?other=1",
        "https://mobyproject.org/buildkit@v1#other",
        "https://mobyproject.org.evil.invalid/buildkit@v1",
        "https://github.com.evil.invalid/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md",
        "https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md.evil",
        "https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md?other=1",
        "http://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md",
    ],
)
def test_unknown_build_types_fail_before_receipt(
    tmp_path: Path, legacy: bool, build_type: object
) -> None:
    fixture(tmp_path)
    provenance = provenance_fixture(legacy=legacy)
    container = provenance if legacy else provenance["buildDefinition"]
    assert isinstance(container, dict)
    container["buildType"] = build_type
    (tmp_path / "api.provenance.json").write_text(json.dumps({"SLSA": provenance}))
    with pytest.raises(ValueError, match="BuildKit provenance"):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    assert not (tmp_path / "images.json").exists()
    assert not (tmp_path / "IMAGE_SHA256SUMS").exists()


@pytest.mark.parametrize("legacy", [False, True])
def test_known_build_types_cannot_be_relocated_to_the_other_schema(legacy: bool) -> None:
    provenance = provenance_fixture(legacy=legacy)
    if legacy:
        provenance["buildType"] = (
            "https://github.com/moby/buildkit/blob/master/docs/attestations/slsa-definitions.md"
        )
    else:
        provenance["buildDefinition"]["buildType"] = "https://mobyproject.org/buildkit@v1"
    with pytest.raises(ValueError, match="unsupported BuildKit provenance"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize("key", ["buildType", "builder", "invocation", "materials", "metadata"])
def test_legacy_fields_cannot_be_mixed_into_v1(key: str) -> None:
    provenance = provenance_fixture()
    provenance[key] = provenance_fixture(legacy=True)[key]
    with pytest.raises(ValueError, match="mixed BuildKit provenance schemas"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize(
    "field",
    [
        ("buildDefinition",),
        ("buildDefinition", "externalParameters"),
        ("buildDefinition", "externalParameters", "configSource"),
        ("buildDefinition", "externalParameters", "configSource", "path"),
        ("buildDefinition", "externalParameters", "request"),
        ("buildDefinition", "externalParameters", "request", "frontend"),
        ("buildDefinition", "internalParameters"),
        ("buildDefinition", "resolvedDependencies"),
        ("runDetails",),
        ("runDetails", "builder"),
        ("runDetails", "metadata"),
        ("runDetails", "metadata", "startedOn"),
        ("runDetails", "metadata", "finishedOn"),
    ],
)
@pytest.mark.parametrize("value", [None, {}, [], "", False])
def test_v1_requires_well_formed_observed_structure(field: tuple[str, ...], value: object) -> None:
    provenance = provenance_fixture()
    container = provenance
    for key in field[:-1]:
        container = container[key]
    container[field[-1]] = value
    with pytest.raises(ValueError, match="BuildKit provenance"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("value", [None, [], "", False])
def test_request_arguments_require_an_object(legacy: bool, value: object) -> None:
    provenance = provenance_fixture(legacy=legacy)
    request = (
        provenance["invocation"]["parameters"]
        if legacy
        else provenance["buildDefinition"]["externalParameters"]["request"]
    )
    request["args"] = value
    with pytest.raises(ValueError, match="BuildKit provenance"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("value", [None, {}, [], False])
def test_builder_id_must_be_a_string_even_when_empty_is_valid(legacy: bool, value: object) -> None:
    provenance = provenance_fixture(legacy=legacy)
    builder = provenance["builder"] if legacy else provenance["runDetails"]["builder"]
    builder["id"] = value
    with pytest.raises(ValueError, match="BuildKit provenance"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        [],
        [{}],
        [{"uri": "", "digest": {"sha256": "a" * 64}}],
        [{"uri": "pkg:docker/example@1", "digest": {}}],
        [{"uri": "pkg:docker/example@1", "digest": {"sha256": False}}],
    ],
)
def test_dependencies_cannot_be_empty_or_malformed(legacy: bool, value: object) -> None:
    provenance = provenance_fixture(legacy=legacy)
    container = provenance if legacy else provenance["buildDefinition"]
    container["materials" if legacy else "resolvedDependencies"] = value
    with pytest.raises(ValueError, match="BuildKit provenance"):
        EVIDENCE._validate_buildkit_provenance(provenance)


@pytest.mark.parametrize(
    "filename,value",
    [
        ("api.sbom.json", {}),
        ("api.sbom.json", {"SPDX": {"spdxVersion": "SPDX-2.3", "packages": []}}),
        ("web.provenance.json", {"SLSA": {"builder": "unverified"}}),
        ("api.build.json", {"containerimage.digest": "sha256:" + "f" * 64}),
        ("api.identity.json", {"org.opencontainers.image.revision": "d" * 40}),
        ("runtime-rehearsal.json", {"source_revision": "d" * 40}),
    ],
)
def test_incomplete_or_mismatched_evidence_fails_before_receipt(
    tmp_path: Path, filename: str, value: object
) -> None:
    fixture(tmp_path)
    (tmp_path / filename).write_text(json.dumps(value))
    with pytest.raises(ValueError):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    assert not (tmp_path / "images.json").exists()


def test_image_publication_requires_main_signature_ancestry_approval_and_no_overwrite() -> None:
    workflow = (ROOT / ".github/workflows/publish-images.yml").read_text()
    for guard in (
        "refs/heads/main",
        "git verify-tag",
        "git merge-base --is-ancestor",
        "environment: community-release",
        "Refusing to replace an existing image tag",
        '"ERROR: $image: not found"',
        "Registry absence was not confirmed",
        "runtime-rehearsal.json",
        "docker image inspect",
        "--sbom=true",
        "--provenance=mode=max",
        "--platform linux/amd64",
        "IMAGE_SHA256SUMS",
    ):
        assert guard in workflow
    assert "--clobber" not in workflow
    assert "latest" not in workflow
    assert workflow.index("git verify-tag") < workflow.index("packages: write")
    assert "ref: ${{ needs.validate.outputs.sha }}" in workflow
    assert "\n  workflow_call:\n" in workflow
    assert "workflow_dispatch:" not in workflow
    assert 'test "$sha" = "$EXPECTED_RELEASE_SHA"' in workflow
    assert "gh release upload" not in workflow


def test_validated_image_artifact_retains_only_the_ten_public_evidence_files() -> None:
    workflow = (ROOT / ".github/workflows/publish-images.yml").read_text()
    name = "Retain validated image evidence before final release publication"
    artifact = workflow.split(f"- name: {name}\n", 1)[1].split("- name:", 1)[0]
    paths = artifact.split("path: |\n", 1)[1].split("if-no-files-found:", 1)[0]
    expected = {
        "IMAGE_DIGESTS",
        "IMAGE_SHA256SUMS",
        "images.json",
        "runtime-rehearsal.json",
        *(
            f"{kind}.{suffix}.json"
            for kind in ("api", "web")
            for suffix in ("sbom", "provenance", "identity")
        ),
    }
    assert {line.strip() for line in paths.splitlines() if line.strip()} == {
        f"image-evidence/{filename}" for filename in expected
    }
    assert "actions/upload-artifact@043fb46d1a93c77aae656e7c1c64a875d1fc6a0a" in artifact
    assert "name: community-image-evidence-${{ inputs.tag }}" in artifact
    assert "if-no-files-found: error" in artifact and "retention-days: 14" in artifact
    assert "include-hidden-files: false" in artifact
    assert "if:" not in artifact and "continue-on-error" not in artifact
    assert "*." not in paths and ".build.json" not in paths
    assert workflow.index("image_evidence.py --directory") < workflow.index(name)
    assert workflow.index("rehearse.py --confirm DISPOSABLE") < workflow.index(name)


@pytest.mark.parametrize(
    "field,value",
    [
        ("api_reference", "ghcr.io/example/community-api@sha256:" + "d" * 64),
        ("source_revision", "d" * 40),
        ("backup_restore", False),
        ("erasure_replay", False),
        ("preupgrade_snapshot_rollback", False),
    ],
)
def test_rehearsal_must_match_the_executed_published_images(
    tmp_path: Path, field: str, value: object
) -> None:
    fixture(tmp_path)
    path = tmp_path / "runtime-rehearsal.json"
    document = json.loads(path.read_text())
    document[field] = value
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    assert not (tmp_path / "images.json").exists()


@pytest.mark.parametrize(
    "field",
    [
        "fresh_start",
        "upgrade",
        "backup_restore",
        "erasure_replay",
        "preupgrade_snapshot_rollback",
        "synthetic_only",
        "synthetic_corpus_bootstrap",
        "fresh_candidate_without_corpus",
    ],
)
@pytest.mark.parametrize("value", [None, False, 1, "true"])
def test_runtime_acceptance_requires_explicit_boolean_evidence(
    tmp_path: Path, field: str, value: object
) -> None:
    fixture(tmp_path)
    path = tmp_path / "runtime-rehearsal.json"
    document = json.loads(path.read_text())
    if value is None:
        document.pop(field)
    else:
        document[field] = value
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="successful same-revision runtime rehearsal"):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    assert not (tmp_path / "images.json").exists()


def test_runtime_rehearsal_is_a_required_ci_and_release_step() -> None:
    for name in ("ci.yml", "release.yml"):
        workflow = (ROOT / ".github/workflows" / name).read_text()
        assert "rehearse.py --confirm DISPOSABLE" in workflow
        assert (
            "--upgrade-from ghcr.io/somnaiseresearch/community-api@sha256:"
            "31b374cfb4b45c2cceb6a609d3b0ec8853ee47cd0a3d1588dfa48305bcb3498d" in workflow
        )
        assert "NEXT_PUBLIC_APP_URL=http://localhost " in workflow
        assert "localhost:18080" not in workflow
    driver = (ROOT / "deploy/community/rehearse.py").read_text()
    assert "uuid4().hex" in driver
    assert "Refusing to reuse an existing Compose project" in driver
    assert 'environment["SIX_BIND_ADDRESS"] = "127.0.0.1"' in driver
    assert 'environment["SIX_ENFORCE_LEGAL_ACCEPTANCE"] = "true"' in driver
    assert "--env-file" in driver
    assert "restore.sh" in driver
    assert 'phase("verify")' in driver
    assert "capture_output=True" in driver


@pytest.mark.parametrize("kind", ["API", "web"])
def test_published_images_require_pinned_critical_vulnerability_scans(kind: str) -> None:
    workflow = (ROOT / ".github/workflows/publish-images.yml").read_text()
    scan_name = f"Scan the exact published {kind} digest for fixable critical vulnerabilities"
    scan = workflow.split(f"- name: {scan_name}\n", 1)[1].split("- name:", 1)[0]
    assert "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25" in scan
    assert "version: v0.69.3" in scan
    assert "scan-type: image" in scan
    assert f"image-ref: ${{{{ steps.built-images.outputs.{kind.lower()} }}}}" in scan
    assert "scanners: vuln" in scan
    assert "severity: CRITICAL" in scan
    assert "ignore-unfixed: true" in scan
    assert 'exit-code: "1"' in scan
    assert "continue-on-error" not in scan
    assert "if:" not in scan
    assert workflow.index('docker pull "$ref"') < workflow.index(scan_name)
    assert workflow.index(scan_name) < workflow.index("Validate SBOMs and write")
    assert workflow.index(scan_name) < workflow.index("Retain validated image evidence")
    assert 'printf \'%s=%s\\n\' "$kind" "$ref" >> "$GITHUB_OUTPUT"' in workflow


@pytest.mark.parametrize("name,job", [("ci.yml", "api"), ("release.yml", "application-api")])
def test_postgres_concurrency_contract_is_not_silently_skipped(name: str, job: str) -> None:
    workflow = (ROOT / ".github/workflows" / name).read_text()
    api = workflow.split(f"\n  {job}:\n", 1)[1].split("\n  web", 1)[0]
    assert "postgres:16-alpine@sha256:" in api
    assert "57c72fd2a128e416c7fcc499958864df5301e940bca0a56f58fddf30ffc07777" in api
    assert "127.0.0.1:5432:5432" in api
    assert "POSTGRES_DB: community_ci" in api
    assert "POSTGRES_HOST_AUTH_METHOD: trust" in api
    assert "--health-cmd" in api
    step = api.split("- name: Test fresh PostgreSQL migrations and concurrent queue claims\n", 1)[1]
    step = step.split("- name:", 1)[0]
    assert (
        "SIX_TEST_POSTGRES_URL: postgresql+psycopg://postgres@127.0.0.1:5432/community_ci" in step
    )
    assert "uv run --frozen --no-sync pytest -q tests/test_postgres_runtime.py" in step
    assert "if:" not in step and "continue-on-error" not in step
    assert api.index("Test fresh PostgreSQL migrations") < api.index("ruff check")


@pytest.mark.parametrize("name", ["ci.yml", "release.yml"])
@pytest.mark.parametrize("kind", ["API", "web"])
def test_candidate_images_are_scanned_before_any_source_release(name: str, kind: str) -> None:
    workflow = (ROOT / ".github/workflows" / name).read_text()
    job = workflow.split("\n  self-hosting:\n", 1)[1].split("\n  tag-security:", 1)[0]
    scan_name = f"Scan the candidate {kind} image for fixable critical vulnerabilities"
    scan = job.split(f"- name: {scan_name}\n", 1)[1].split("- name:", 1)[0]
    assert "aquasecurity/trivy-action@ed142fd0673e97e23eac54620cfb913e5ce36c25" in scan
    assert "version: v0.69.3" in scan
    assert "scan-type: image" in scan
    tag = "ci" if name == "ci.yml" else "${{ needs.validate.outputs.public-version }}"
    assert f"image-ref: sixsentences-community-{kind.lower()}:{tag}" in scan
    assert "severity: CRITICAL" in scan and "ignore-unfixed: true" in scan
    assert 'exit-code: "1"' in scan and "scanners: vuln" in scan
    assert "if:" not in scan and "continue-on-error" not in scan
    assert job.index(scan_name) < job.index("rehearse.py --confirm DISPOSABLE")


@pytest.mark.parametrize(
    "field,value",
    [
        ("baseline_bootstrap", {}),
        ("rollback_database_revision", "unexpected_schema"),
        ("rollback_data_lossless", True),
        ("schema_downgrade", True),
    ],
)
def test_image_evidence_requires_explicit_historical_bootstrap_scope(
    tmp_path: Path, field: str, value: object
) -> None:
    fixture(tmp_path)
    path = tmp_path / "runtime-rehearsal.json"
    document = json.loads(path.read_text())
    document[field] = value
    path.write_text(json.dumps(document))
    with pytest.raises(ValueError, match="historical baseline compatibility"):
        EVIDENCE.prepare(tmp_path, "v0.2.0-alpha.2", "c" * 40)
    assert not (tmp_path / "images.json").exists()
