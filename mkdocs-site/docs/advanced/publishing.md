# Quick Guide: Publishing on PyPI

`baselith-core` is published to PyPI by the CI pipeline, not by hand. This
guide explains what the pipeline does and how to dry-run a build locally.

## 1. Versioning is automatic

The version lives in `baselith/core/_version.py` (single source of truth):

```python
__version__ = "0.31.0"
```

The number itself is derived, never chosen: semantic-release reads the
Conventional Commits merged to `main` — `fix:`/`perf:` bump PATCH, `feat:` bumps
MINOR, a `BREAKING CHANGE:` footer bumps MAJOR. See
[Versioning & Deprecation](versioning-and-deprecation.md).

`main` is pull-request-only (a repository ruleset), and a workflow's
`GITHUB_TOKEN` can never bypass a ruleset, so the release job **cannot commit
the bump back**. Run `.releaserc`'s `prepareCmd` in the release-prep pull
request instead — it rewrites every file that carries the version in one go —
and add the CHANGELOG entry there.

That step is not optional. `.releaserc` carries a `verifyReleaseCmd` that
compares the version semantic-release computed with the one in
`baselith/core/_version.py`, before any tag is created, and **refuses the
release when they differ**. The artifacts are built from the tag, so the tag
has to hold the version that is published; a release whose commits add up to a
version nobody set in the tree (a forgotten bump, or a footer that turned a
minor into a major) stops with a message naming both numbers and publishes
nothing. Set the version in a pull request and the next run on `main` releases.

## 2. The release pipeline

Four jobs in `.github/workflows/ci.yml`, run only on `main`. They are separate
so that no job holds, at the same time, code fetched at run time, a token that
writes to the repository, and the identity that signs:

| Job | Does | May write | May sign |
| --- | ---- | --------- | -------- |
| `release` | runs semantic-release: checks the version, tags `v<version>`, creates the GitHub Release | the tag and the release | no |
| `build_dist` | checks out **the tag**, installs the build tools from `scripts/release/build-requirements.txt` with `--require-hashes`, builds the wheel and the sdist with `python -m build --no-isolation`, generates the CycloneDX SBOM from `uv.lock` | nothing | no |
| `attest_dist` | downloads the two artifacts, attests build provenance and the SBOM for `dist/*`, attaches `sbom.json` to the release. It checks out nothing and installs nothing | the release asset | yes |
| `publish_pypi` | publishes `dist/` with `pypa/gh-action-pypi-publish` and **trusted publishing** (OIDC through the `pypi` environment; no API token), PEP 740 attestations enabled | nothing | PyPI's own attestation |

`release` waits on the test suites and on every gate that guards what ships:
the secret scan, the lockfile check, the Trivy dependency scan, the OpenAPI
drift gate, the client SDKs and the image build. A gate that is skipped because
its inputs did not change does not hold the release back; one that fails does,
whatever branch protection is configured to require.

`package_smoke`, which runs on pull requests, installs the same hash-pinned
build tools and builds the same way, so the release is built by the tools that
were tested.

There is nothing to type: merge a releasable commit to `main` and the wheel
appears on PyPI once the four jobs are green.

### Verifying a release

Every wheel and sdist carries two attestations, signed by the release workflow
through Sigstore and bound to the file's digest:

```bash
pip download baselith-core==<version> --no-deps -d dist/

# Built by this repository's workflow, from the tagged commit
gh attestation verify dist/baselith_core-<version>-py3-none-any.whl \
  --repo baselithcore/baselithcore

# The dependency list produced with it
gh attestation verify dist/baselith_core-<version>-py3-none-any.whl \
  --repo baselithcore/baselithcore \
  --predicate-type https://cyclonedx.org/bom
```

The SBOM attached to the GitHub Release is the same document; the attestation
is what says it has not been replaced since. Because the build is reproducible
(`SOURCE_DATE_EPOCH` is the tagged commit's date), checking out the tag,
installing `scripts/release/build-requirements.txt` and running `python -m
build --no-isolation` on Linux yields the published files.

## 3. Local dry-run (build only)

To check that the package still builds and its metadata is valid, without
publishing:

```bash
pip install --require-hashes -r scripts/release/build-requirements.txt
pip install twine
python -m build --no-isolation
twine check dist/*
```

This creates `dist/` with the sdist and wheel. Do not `twine upload` from a
workstation — the PyPI project is configured for trusted publishing from CI,
which is where the provenance attestations come from.

!!! tip "Testing a change to the packaging"
    Inspect the wheel contents with `unzip -l dist/*.whl` — for example to
    confirm that a plugin's built assets are included and its sources are not.
