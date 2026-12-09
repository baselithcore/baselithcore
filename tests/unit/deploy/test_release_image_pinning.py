"""The release image is built from one resolved commit that is on ``main``.

A bare ``ref: <tag>`` is ambiguous with a branch of the same name (checkout
tries the branch first), and a tag that moves between the build job and the
publish job would split a release across two trees. ``meta`` therefore resolves
the tag to a SHA once, refuses a commit that is not part of ``main``, and every
job checks out that SHA.
"""

from __future__ import annotations

from pathlib import Path

import yaml

WORKFLOW = (
    Path(__file__).resolve().parents[3] / ".github" / "workflows" / "release-image.yml"
)


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _checkout_refs(workflow: dict) -> dict[str, str]:
    refs: dict[str, str] = {}
    for name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                refs[name] = str(step.get("with", {}).get("ref", ""))
    return refs


def test_every_checkout_takes_the_pinned_commit_never_a_tag_name():
    refs = _checkout_refs(_workflow())

    assert set(refs) == {"build-amd64", "build-arm64", "scan", "publish"}
    for job, ref in refs.items():
        assert ref == "${{ needs.meta.outputs.sha }}", f"{job} checks out {ref!r}"


def test_every_job_that_checks_out_waits_for_meta():
    workflow = _workflow()

    for job in _checkout_refs(workflow):
        assert "meta" in workflow["jobs"][job]["needs"], job


def test_meta_exports_the_commit_and_refuses_one_that_is_not_on_main():
    meta = _workflow()["jobs"]["meta"]
    step = next(s for s in meta["steps"] if s.get("id") == "commit")

    assert meta["outputs"]["sha"] == "${{ steps.commit.outputs.sha }}"
    assert "compare/main..." in step["run"]
    assert "identical|behind" in step["run"]


def test_the_moving_tags_only_move_forward():
    meta = _workflow()["jobs"]["meta"]
    step = next(s for s in meta["steps"] if s.get("id") == "meta")

    assert "sort -V" in step["run"]
    assert "older than the newest release" in step["run"]


def test_the_image_revision_names_the_commit_that_was_built():
    """``github.sha`` is the commit that started the run: when ci.yml calls this
    workflow that is the one BEFORE the version bump, not the built tree."""
    text = WORKFLOW.read_text(encoding="utf-8")

    assert "image.revision=${{ github.sha }}" not in text
    assert "GITHUB_SHA" not in text
    assert text.count("image.revision=${{ needs.meta.outputs.sha }}") == 2
    assert "image.revision=${REVISION}" in text
