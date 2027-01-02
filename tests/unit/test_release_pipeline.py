"""Who may do what on the way from a merge to a published artifact.

A release is three things an attacker would want one job to hold together: the
right to run code fetched at run time, a token that writes to the repository,
and an identity that signs. The pipeline keeps them apart, and these tests
hold the separation: nothing here can run the pipeline, so they read it.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BUILD_REQUIREMENTS = REPO_ROOT / "scripts" / "release" / "build-requirements.txt"
SIGNING = {"id-token", "attestations"}


def _jobs(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))["jobs"]


def _uses(job: dict[str, Any]) -> list[str]:
    return [step["uses"].split("@")[0] for step in job["steps"] if "uses" in step]


def _scripts(job: dict[str, Any]) -> str:
    return "\n".join(step.get("run", "") for step in job["steps"])


def _verify_command() -> str:
    config = json.loads((REPO_ROOT / ".releaserc").read_text(encoding="utf-8"))
    for entry in config["plugins"]:
        if isinstance(entry, list) and entry[0] == "@semantic-release/exec":
            return str(entry[1]["verifyReleaseCmd"])
    raise AssertionError("@semantic-release/exec is not configured")


# ---------------------------------------------------------------------------
# The tag holds what is published
# ---------------------------------------------------------------------------


def _version_in_tree() -> str:
    text = (REPO_ROOT / "baselith/core/_version.py").read_text(encoding="utf-8")
    found = re.search(r'^__version__ = "([^"]+)"$', text, flags=re.M)
    assert found is not None
    return found.group(1)


@pytest.mark.parametrize("drift", ["", ".1", "0"])
def test_a_release_the_tree_does_not_carry_is_refused(drift: str) -> None:
    """The prepare step rewrites files on the runner that no commit holds.

    Built from there, the wheel says one version and the tag's tree another.
    The verify step runs before the tag exists and stops the release instead.
    """
    version = _version_in_tree() + drift
    command = _verify_command()
    assert "${nextRelease.version}" in command
    shell = shutil.which("sh")
    assert shell is not None
    result = subprocess.run(
        [shell, "-c", command.replace("${nextRelease.version}", version)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert (result.returncode == 0) is (drift == ""), result.stderr
    if drift:
        assert version in result.stderr


def test_the_artifacts_are_built_from_the_tag() -> None:
    build = _jobs("ci.yml")["build_dist"]
    checkout = next(s for s in build["steps"] if "checkout" in s.get("uses", ""))
    assert (
        checkout["with"]["ref"] == "v${{ needs.release.outputs.new_release_version }}"
    )
    assert checkout["with"]["persist-credentials"] is False
    assert "python -m build --no-isolation" in _scripts(build)


# ---------------------------------------------------------------------------
# No job both runs fetched code and signs
# ---------------------------------------------------------------------------


def test_the_job_that_runs_release_plugins_cannot_sign() -> None:
    release = _jobs("ci.yml")["release"]
    assert not SIGNING & set(release["permissions"])
    assert "python" not in _scripts(release)


def test_the_job_that_builds_can_write_nowhere() -> None:
    assert _jobs("ci.yml")["build_dist"]["permissions"] == {"contents": "read"}


def test_the_job_that_signs_runs_nothing_it_fetched() -> None:
    """It holds a write token and the signing identity, so it only signs."""
    attest = _jobs("ci.yml")["attest_dist"]
    assert set(_uses(attest)) == {
        "actions/download-artifact",
        "actions/attest-build-provenance",
        "actions/attest",
    }
    scripts = _scripts(attest).strip()
    assert scripts == 'gh release upload "$TAG" sbom.json --clobber'
    sbom = next(
        s for s in attest["steps"] if s.get("uses", "").startswith("actions/attest@")
    )
    assert sbom["with"] == {"subject-path": "dist/*", "sbom-path": "sbom.json"}


def test_nothing_is_published_that_was_not_attested() -> None:
    jobs = _jobs("ci.yml")
    assert jobs["attest_dist"]["needs"] == ["release", "build_dist"]
    assert "attest_dist" in jobs["publish_pypi"]["needs"]
    assert jobs["publish_pypi"]["permissions"] == {"id-token": "write"}
    assert jobs["publish_pypi"]["environment"]["name"] == "pypi"


@pytest.mark.parametrize("job", ["build_dist", "attest_dist", "publish_pypi"])
def test_a_skipped_gate_does_not_skip_the_release(job: str) -> None:
    """Without a status function GitHub prepends ``success()``.

    That fails when any ancestor was skipped, and on a verified push to main
    every gate is skipped by design.
    """
    condition = _jobs("ci.yml")[job]["if"]
    assert "!cancelled() && !failure()" in condition
    assert "needs.release.outputs.new_release_published == 'true'" in condition


@pytest.mark.parametrize(
    "gate",
    [
        "python_test",
        "integration_test",
        "gitleaks",
        "uv_lock_check",
        "trivy_scan",
        "openapi_drift",
        "sdk",
        "image_build",
    ],
)
def test_the_release_waits_on_every_gate(gate: str) -> None:
    """Branch protection is a setting; the needs graph is in the repository."""
    jobs = _jobs("ci.yml")
    assert gate in jobs["release"]["needs"]
    # A gate that only runs on pull requests would be skipped on every push to
    # main; that is fine for this job (see above) but would prove nothing.
    assert "pull_request" not in str(jobs[gate].get("if", ""))


#: What runs after the merge: nothing a pull request can wait for.
_RELEASE_PATH = {
    "release",
    "build_dist",
    "attest_dist",
    "publish_pypi",
    "release_image",
}


def test_the_merge_gate_waits_on_every_job_of_a_pull_request() -> None:
    """A job added to the workflow and not here could fail without anyone knowing."""
    jobs = _jobs("ci.yml")
    gate = jobs["merge_gate"]
    assert set(gate["needs"]) == set(jobs) - _RELEASE_PATH - {"merge_gate"}
    # Skipped because a dependency failed, it would satisfy a required check.
    assert "always()" in gate["if"]


# ---------------------------------------------------------------------------
# The tools that build the release are pinned by hash
# ---------------------------------------------------------------------------


def test_every_build_tool_is_pinned_with_its_hashes() -> None:
    text = BUILD_REQUIREMENTS.read_text(encoding="utf-8")
    body = "\n".join(
        line for line in text.splitlines() if not line.startswith("#")
    ).replace("\\\n", " ")
    entries = [line for line in body.splitlines() if line.strip()]
    assert {e.split("==")[0] for e in entries} >= {"build", "setuptools", "wheel"}
    for entry in entries:
        assert re.match(r"^[\w.-]+==[\w.]+ ", entry), entry
        assert "--hash=sha256:" in entry, entry


@pytest.mark.parametrize("job", ["package_smoke", "build_dist"])
def test_the_smoke_test_and_the_release_build_with_the_same_tools(job: str) -> None:
    scripts = _scripts(_jobs("ci.yml")[job])
    assert "--require-hashes -r scripts/release/build-requirements.txt" in scripts
    assert "python -m build --no-isolation" in scripts
    before_build = scripts.split("python -m build")[0]
    assert "pip install" not in before_build.replace(
        "pip install --require-hashes -r scripts/release/build-requirements.txt", ""
    )


# ---------------------------------------------------------------------------
# The image
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("leg", ["build-amd64", "build-arm64"])
def test_a_release_image_restores_no_shared_cache(leg: str) -> None:
    """The cache tag can be moved by any run that may write packages.

    BuildKit trusts the layers it restores, so a planted one would ship inside
    an image this workflow signs as built from the tagged source.
    """
    job = _jobs("release-image.yml")[leg]
    build = next(s for s in job["steps"] if s.get("id") == "build")
    assert "cache-from" not in build["with"]
    assert "cache-to" not in build["with"]
    assert build["with"]["no-cache"] is True
    # The Dockerfile runs here; the signature is made where it does not.
    assert not SIGNING & set(job["permissions"])


def test_only_the_job_that_publishes_the_image_can_sign_it() -> None:
    jobs = _jobs("release-image.yml")
    signers = {
        name for name, job in jobs.items() if "id-token" in job.get("permissions", {})
    }
    assert signers == {"publish"}


# ---------------------------------------------------------------------------
# The docs site
# ---------------------------------------------------------------------------


def test_the_docs_build_of_a_pull_request_cannot_write_the_site() -> None:
    jobs = _jobs("docs.yml")
    assert jobs["build"]["permissions"] == {"contents": "read"}
    assert "actions/configure-pages" in _uses(jobs["deploy"])
    assert "refs/heads/main" in jobs["deploy"]["if"]


# ---------------------------------------------------------------------------
# Accepted risk
# ---------------------------------------------------------------------------


def test_every_accepted_vulnerability_has_a_reason_and_an_end_date() -> None:
    """An exception with no date is a finding nobody will look at again."""
    register = yaml.safe_load(
        (REPO_ROOT / ".trivyignore.yaml").read_text(encoding="utf-8")
    )
    entries = register["vulnerabilities"]
    assert entries
    for entry in entries:
        assert isinstance(entry["expired_at"], dt.date), entry["id"]
        assert len(str(entry.get("statement", "")).strip()) > 40, entry["id"]
    assert len({entry["id"] for entry in entries}) == len(entries)
