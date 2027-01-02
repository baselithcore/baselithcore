# ============================================================
# BaselithCore container image — the ONLY one
# ============================================================
# This replaces `Dockerfile-slim` (single-stage, local/dev) and
# `Dockerfile-full` (multi-stage, released). Two files that installed the same
# `requirements.txt` were not two products, they were one product and a drift
# source, and they had drifted in both directions:
#
#   * The names were backwards. "slim" was the BIGGER image (5.26GB against
#     4.83GB) because it kept build-essential, git, curl, wget and make in its
#     shipped layer, while "full" was the hardened multi-stage one.
#   * `values.yaml` told operators to pick a `slim` tag that "excludes heavy
#     browser/OCR extras" and a `full` tag for when they need them. No build
#     ever produced either: both installed the same Playwright, Chromium and
#     pytesseract.
#   * The RELEASED image had no `baselith` console script — the multi-stage
#     build never ran `pip install .`. The Helm chart's worker Deployment runs
#     `["baselith", "queue", "worker"]`, so that pod could only CrashLoop with
#     "baselith: not found". `baselith doctor` was equally unavailable.
#   * The released image was also missing the thread caps below, so torch and
#     OpenBLAS each sized their pools from the HOST's core count, ignoring the
#     container's CPU limit — the classic oversubscription that shows up as
#     latency under load.
#
# One file, three stages. `--target deps` gets a shell with the toolchain if
# you need to debug a dependency build; the default target is the runtime.
#
# ============================================================
# Stage 1: dependencies — heavy and cache-stable
# ============================================================
# Digest-pinned: same Dockerfile at the same commit builds the same base.
# Refresh the digest deliberately when bumping the base image — and note that
# "deliberately" has a deadline attached: the pin freezes the Debian package
# set too, so an untouched digest accumulates distro CVEs until the post-push
# Trivy gate in release-image.yml fails the release. That is exactly how an
# earlier pin (2c941e86) ended: 30 HIGH/CRITICAL findings with fixes
# available, in util-linux (CVE-2026-53612/53613/53614) and openssl
# (CVE-2026-14456). Verify a candidate before pinning it:
#   trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
#     python:3.12-slim@sha256:<candidate>
# The digest below was checked that way and reports zero.
#
# No --platform=$BUILDPLATFORM: this stage installs native wheels (torch,
# psycopg, cryptography ...) that are copied verbatim into the runtime stage,
# so it must run on the *target* architecture — a builder pinned to the build
# host would ship amd64 .so files inside the arm64 image of a multi-arch push.
# The release workflow builds each platform on a runner of that architecture.
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS deps

WORKDIR /app

# --- Build-time args ---
ARG EMBEDDER_MODEL="BAAI/bge-m3"
ARG RERANKER_MODEL="cross-encoder/ms-marco-MiniLM-L-6-v2"
# `local` (default): torch, sentence-transformers and the pre-cached models,
# for plugins that still run a model in-process. `remote`: none of them —
# embedding and reranking come from the core inference services (TEI over
# HTTP, baselith.core.services.inference), so the API image carries no ML runtime. Any
# plugin listed in configs/inprocess_ml_allowlist.yaml needs `local`.
ARG ML_RUNTIME="local"

ENV PIP_DISABLE_PIP_VERSION_CHECK=on \
    PYTHONDONTWRITEBYTECODE=1 \
    TRANSFORMERS_CACHE=/build/models \
    HF_HOME=/build/models \
    HUGGINGFACE_HUB_CACHE=/build/models \
    SENTENCE_TRANSFORMERS_HOME=/build/models \
    BUILD_EMBEDDER_MODEL=${EMBEDDER_MODEL} \
    BUILD_RERANKER_MODEL=${RERANKER_MODEL}

# build-essential only: it is what a source distribution needs to compile.
# `git` went with the consolidation (no requirement is a VCS URL) and so did
# `ssdeep`/`libfuzzy-dev` — no package, module or plugin in this repo
# references them, and the released image has never carried libfuzzy at
# runtime, so nothing could have been linking it.
#
# BuildKit cache mounts (this file requires BuildKit — Docker >= 23, which is
# what buildx in release-image.yml and `docker compose build` both use). The
# downloaded .debs and the package lists live in a cache that survives between
# builds instead of being re-fetched every time, and because a cache mount is
# not part of the layer, neither of them ends up in the image — which is what
# the old trailing `rm -rf /var/lib/apt/lists/*` was there to guarantee.
# `docker-clean` has to go first: the base image installs it precisely to
# delete the .debs after every apt run, which would empty the cache we just
# mounted. `sharing=locked` serialises concurrent builds on the same cache
# rather than letting two apt processes corrupt it.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends build-essential

# --- The dependency set, materialised from the lock ---
# uv.lock, not requirements.txt. requirements.txt carries the same *specs* as
# pyproject.toml — ranges, by design, because it is a library contract — so
# `pip install -r requirements.txt` resolved every transitive dependency to
# whatever was newest on the morning of the build. The image therefore ran a
# combination no test ever saw, and two builds of the same commit were two
# different images. `uv export --frozen` emits the exact set uv.lock pins, i.e.
# the one CI installs and tests against. requirements.txt stays as the
# human-readable mirror of the spec surface (and as the subject of the
# `requirements_sync` gate), it is just no longer what the image installs.
#
# The extras are the capability groups the image bakes in. Two were removed once
# the built image was actually inspected, because they could not work inside it:
#
#   * `ocr` (pytesseract, pdf2image). Both are thin wrappers around SYSTEM
#     binaries — `tesseract` and poppler's `pdftoppm` — and no stage here
#     installs either. Verified on the built image: `pytesseract
#     .get_tesseract_version()` raises TesseractNotFoundError and `command -v
#     pdftoppm` finds nothing. baselith/plugins/document_sources/ocr_backends.py catches
#     that and degrades, so nothing crashed; the packages were simply ~10MB of
#     a capability the image can never deliver. An operator who needs OCR
#     derives an image that apt-installs tesseract-ocr + poppler-utils and adds
#     the extra back.
#   * `computer_use` (pyautogui, mss). Both need an X11 display. In this
#     headless server image `import pyautogui` raises KeyError: 'DISPLAY' and
#     mss raises "Cannot connect to display". Nothing in this repo
#     imports them.
#
# The `grep -v` drops the CUDA runtime, triton and the CUDA Python bindings.
# They are dependencies of the PyPI torch wheel, which is what uv.lock
# resolved; this image installs the CPU build from download.pytorch.org
# instead (see the next step), and that wheel needs none of them. Left in, they
# add several GB of GPU libraries that nothing in the image ever loads.
#
# `cuda-` belongs in that pattern and was missing: torch 2.13.0 declares
# `cuda-bindings` on linux, which pulls `cuda-pathfinder`, and neither matches
# `^nvidia-` or `^triton`. 27MB of CUDA bindings shipped in every "CPU-only"
# image while the guard below reported success — see the note there.
#
# WITH hashes. Pinned versions alone say which release to fetch, not which
# bytes: a re-uploaded or tampered artifact on the index (or a compromised
# mirror/proxy in between) would install silently. The export carries every
# sha256 uv.lock recorded, and the install below runs `--require-hashes`, so a
# single mismatching byte fails the build. Because each requirement is now a
# multi-line block (`name==v \` followed by `--hash=...` continuation lines),
# the CUDA strip is block-aware: a plain `grep -v` on the name line would leave
# its hash lines behind, glued onto the previous requirement.
#
# ML_RUNTIME=remote strips the packages that need torch as well: torch,
# torchvision and every lock entry that depends on torch directly or
# transitively (accelerate, docling-ibm-models, sentence-transformers —
# computed from uv.lock; recompute when the lock changes). The guard after the
# install fails the build if torch still ends up in the prefix.
COPY pyproject.toml uv.lock ./

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=cache,target=/root/.cache/pip \
    pip install uv==0.12.0 \
    && uv export --frozen --no-default-groups --no-emit-project --no-annotate \
        --extra qdrant --extra huggingface --extra rag --extra nlp --extra memory \
        --extra web --extra browser --extra documents \
        --format requirements-txt -o /tmp/requirements.lock.txt \
    && case "${ML_RUNTIME}" in \
         local) strip='^(nvidia-|triton|cuda-)' ;; \
         remote) strip='^(nvidia-|triton|cuda-|torch==|torchvision==|sentence-transformers==|accelerate==|docling-ibm-models==)' ;; \
         *) echo "ERROR: ML_RUNTIME must be 'local' or 'remote', got '${ML_RUNTIME}'" >&2; exit 1 ;; \
       esac \
    && awk -v strip="$strip" '/^[^ #]/ { skip = ($0 ~ strip) } !skip' \
        /tmp/requirements.lock.txt > /tmp/requirements.image.txt \
    && echo "locked set: $(grep -cE '^[a-zA-Z0-9]' /tmp/requirements.image.txt) packages" \
    && if grep -qE '^(nvidia-|triton|cuda-)' /tmp/requirements.image.txt; then \
         echo "ERROR: CUDA requirement survived the strip" >&2; exit 1; \
       fi

# Torch CPU-only, pinned for reproducible builds and kept in step with
# uv.lock. >=2.6 closes CVE-2025-32434 (torch.load RCE). torchaudio is not
# installed: nothing in the image imports it.
#
# torchvision IS installed, from the same CPU index and pinned to the release
# paired with torch 2.13 (0.28.0, the version uv.lock resolves). `docling`, in
# the `documents` extra, depends on it, so the locked set below carries
# `torchvision==0.28.0` — and left to that step it arrives as the PyPI wheel,
# built against the CUDA torch. Next to the CPU torch its C++ ops never
# register: `import transformers` then dies on `operator torchvision::nms does
# not exist`, which took down the model pre-cache step below. Installed here as
# 0.28.0+cpu, the later `==0.28.0` requirement is already satisfied (PEP 440
# lets a local label match a plain pin), exactly as torch is.
#
# Every install targets --prefix /install (the only tree the runtime stage
# copies) and runs with that tree on PYTHONPATH, so pip judges "already
# satisfied" against the prefix rather than this stage's own site-packages.
# That is what keeps the CPU torch: without it pip would either resolve torch
# again from PyPI (the CUDA build) or treat a torch living in site-packages as
# installed and ship a runtime without it.
#
# setuptools goes FIRST, from PyPI, and the order is the whole point.
# `--index-url` below REPLACES PyPI rather than adding to it, so every
# transitive dependency of torch resolves from download.pytorch.org — and that
# mirror's newest setuptools is 78.1.0, one patch below the 78.1.1 that fixes
# CVE-2025-47273. The release image therefore shipped a flagged setuptools
# (plus its vendored jaraco.context and wheel) while uv.lock had long resolved
# 83.0.0. Installing it into the prefix first means the torch step finds the
# requirement already satisfied and never reaches for the mirror's copy; pip
# does not downgrade a satisfied requirement. A floor, not an exact pin, so
# future security releases still flow.
#
# `--no-cache-dir` is gone on purpose: with the BuildKit cache mount below, pip
# reuses its own wheel cache across builds (a rebuild after a lock bump
# re-downloads only what changed) and the cache still never lands in a layer,
# which is the only thing --no-cache-dir was buying.
#
# The locked set installs with `--require-hashes --no-deps`: every artifact is
# checked against uv.lock's sha256, and nothing outside the lock can be pulled
# in by a dependency's own metadata (the lock IS the resolved closure; the
# `pip check` in the next stage proves it is consistent). torch/torchvision
# above are satisfied by the CPU builds already in the prefix, which pip does
# not re-download, so their PyPI hashes in the lock are never consulted; the
# CPU wheels themselves are version-pinned from the PyTorch index (per-arch
# wheel hashes are not in uv.lock, which resolved the PyPI build).
#
# The final `if` is the guard for the CUDA strip in the export step above: if an
# nvidia-* package ever makes it into the prefix, the "CPU-only" image has
# quietly grown by gigabytes, and the build fails instead of pushing it.
#
# It matches `cuda` as well as `nvidia`, and that is not cosmetic: the check
# reads DIRECTORY names in site-packages, and cuda-bindings/cuda-pathfinder
# install a directory called `cuda`. Matching only `^nvidia` meant the guard
# printed nothing while 27MB of CUDA bindings sat in the image — a green light
# that was measuring the wrong thing. The offending names are echoed on
# failure so the next person does not have to go looking for them.
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip \
    && PYTHONPATH=/install/lib/python3.12/site-packages \
       pip install --prefix /install "setuptools>=84.1.0" \
    && if [ "${ML_RUNTIME}" = "local" ]; then \
         PYTHONPATH=/install/lib/python3.12/site-packages \
         pip install --prefix /install \
          torch==2.13.0 \
          torchvision==0.28.0 \
          --index-url https://download.pytorch.org/whl/cpu; \
       fi \
    && PYTHONPATH=/install/lib/python3.12/site-packages \
       pip install --prefix /install --require-hashes --no-deps \
        -r /tmp/requirements.image.txt \
    && if ls /install/lib/python3.12/site-packages | grep -qE '^(nvidia|cuda)'; then \
         echo "ERROR: CUDA packages installed into a CPU-only image" >&2; \
         ls /install/lib/python3.12/site-packages | grep -E '^(nvidia|cuda)' >&2; \
         exit 1; \
       fi \
    && if [ "${ML_RUNTIME}" = "remote" ] \
         && ls /install/lib/python3.12/site-packages | grep -qiE '^(torch|sentence_transformers)'; then \
         echo "ERROR: ML_RUNTIME=remote but an ML runtime is in the image:" >&2; \
         ls /install/lib/python3.12/site-packages | grep -iE '^(torch|sentence_transformers)' >&2; \
         exit 1; \
       fi

# --- The spaCy pipeline ---
# --- Trim what no import reads ---
# The wheels ship their own test suites and torch ships its C++ headers.
# Measured on a built image: 264MB of `tests/` and `test/` directories (torch
# 91, pandas 37, scipy 32, sympy 32, numpy 16, scikit-learn 15, networkx 8,
# spaCy 6, ...) plus 64MB under torch/include. No runtime import resolves into
# a tests package, and the headers serve only torch.utils.cpp_extension and
# inductor's C++ codegen, both of which need a compiler this image does not
# ship. Trimmed here, before the spaCy load check and the sentence-transformers
# pre-cache below, so both of those exercise the trimmed tree and a package
# that did import from its tests directory would fail the build, not the pod.
# `-prune` keeps find out of the directories it is about to delete.
RUN site="/install/lib/python3.12/site-packages" \
    && find "$site" -type d \( -name tests -o -name test \) -prune -exec rm -rf {} + \
    && rm -rf "$site/torch/include" \
    && echo "[docker] site-packages after trim: $(du -sh "$site" | cut -f1)"

# spaCy and its compiled stack (thinc, blis, its slice of numpy) are ~160MB of
# this image, and without a MODEL they buy nothing: baselith/core/config/processing.py
# ships `enable_spacy_documents: bool = Field(default=True)` with
# `spacy_model="en_core_web_sm"`, and baselith/core/nlp/spacy_utils.py catches the
# resulting OSError and falls back to `spacy.blank()` — a sentencizer, no NER,
# no tagger, no lemmatiser. Verified on the built image before this step
# existed: `spacy.load("en_core_web_sm")` raised E050.
#
# So the choice was to drop the `nlp` extra or to add the 15MB that makes the
# 160MB work. Since core enables the feature by DEFAULT, dropping it would ship
# an official image whose core NLP path is permanently degraded; baking the
# model is the coherent half of the trade.
#
# Pinned rather than resolved: `python -m spacy download` fetches
# compatibility.json at build time and picks a version, which is exactly the
# "two builds of the same commit are two different images" problem the uv.lock
# export above exists to avoid. The load check on the next line is the guard
# for the pin — spaCy models are compatible within a minor, so if the `spacy`
# range in pyproject.toml ever resolves past 3.8 this fails the build loudly
# instead of shipping a model the runtime cannot open.
ARG SPACY_MODEL="en_core_web_sm"
ARG SPACY_MODEL_VERSION="3.8.0"
# The wheel is fetched straight from a GitHub release, outside any index that
# would vouch for it, so the URL carries its digest: pip refuses the install if
# the bytes differ. Overriding the two ARGs above therefore means overriding
# this one too — a mismatch fails the build rather than baking an unverified
# model, which is the intended direction to fail in.
ARG SPACY_MODEL_SHA256="1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85"
RUN --mount=type=cache,target=/root/.cache/pip \
    PYTHONPATH=/install/lib/python3.12/site-packages \
    pip install --prefix /install \
      "https://github.com/explosion/spacy-models/releases/download/${SPACY_MODEL}-${SPACY_MODEL_VERSION}/${SPACY_MODEL}-${SPACY_MODEL_VERSION}-py3-none-any.whl#sha256=${SPACY_MODEL_SHA256}" \
    && PYTHONPATH=/install/lib/python3.12/site-packages BAKED_SPACY_MODEL="${SPACY_MODEL}" \
       python -c "import os, spacy; nlp = spacy.load(os.environ['BAKED_SPACY_MODEL']); assert 'ner' in nlp.pipe_names, nlp.pipe_names; print('[docker] spaCy pipeline:', nlp.pipe_names)"

# --- Pre-cache the embedder + reranker ---
# Baked in rather than downloaded on first use: a pod that fetches several
# hundred MB from Hugging Face during its startup probe is a cold start that
# can outlive the probe budget, and it needs egress to huggingface.co from
# production.
#
# Skipped for ML_RUNTIME=remote (there is nothing to load the models with); the
# directory is still created because the runtime stage copies it.
# Pinned like the spaCy wheel above: the revision is the commit of the model
# repository, so two builds of one commit bake the same files, and the digest is
# that of the safetensors weights the image ships. `main` moves, and bge-m3's
# safetensors come from a conversion pull request no revision covers. Another
# EMBEDDER_MODEL or RERANKER_MODEL needs its own two values; a mismatch stops the
# build.
ARG EMBEDDER_REVISION="5617a9f61b028005a4858fdac845db406aefb181"
ARG EMBEDDER_SHA256="993b2248881724788dcab8c644a91dfd63584b6e5604ff2037cb5541e1e38e7e"
ARG RERANKER_REVISION="233902d25c440f23af6f7d6e94d2946bac0bee0a"
ARG RERANKER_SHA256="821d1aa69520101d6e0737f78a042ae25b19e5cb9160701909d10434f4aeb0ae"
RUN mkdir -p /build/models && [ "${ML_RUNTIME}" = "remote" ] || python - <<'PY'
import hashlib, os, sys, threading
from pathlib import Path
site = Path("/install") / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
sys.path.insert(0, site.as_posix())
from sentence_transformers import SentenceTransformer, CrossEncoder
cache = Path(os.environ["HF_HOME"])
pins = {}
for role, loader in (("EMBEDDER", SentenceTransformer), ("RERANKER", CrossEncoder)):
    name, revision = os.environ[f"BUILD_{role}_MODEL"], os.environ[f"{role}_REVISION"]
    loader(name, revision=revision)
    repo = cache / f"models--{name.replace('/', '--')}"
    # The runtime asks for `main`, offline: point it at the pinned commit.
    (repo / "refs").mkdir(exist_ok=True)
    (repo / "refs" / "main").write_text(revision)
    pins[repo] = (revision, os.environ[f"{role}_SHA256"])
    print(f"[docker] cached model: {name} at {revision[:12]}")

# transformers converts a pickled-only repo to safetensors on a background
# thread (`Thread-auto_conversion`), started by the loader above and not
# awaited by it. Python waits for that thread only at interpreter exit, which
# is after the dedupe below. So the same Dockerfile at the same commit built a
# 2.3GB models layer when the download won the race and a 4.7GB one (both
# copies kept) when it lost: measured, back to back, on one machine. Wait for
# it here, so the link step always sees the converted file when there is one.
for thread in threading.enumerate():
    if thread.name == "Thread-auto_conversion":
        thread.join(timeout=900)
        if thread.is_alive():
            print("[docker] warning: safetensors conversion still running after 900s", file=sys.stderr)

# One copy of the weights, in safetensors form. A repo whose `main` carries
# only pytorch_model.bin (bge-m3 does) makes transformers fetch the
# safetensors file from the hub's auto-conversion PR as well, so the cache
# held both: 2 x 2.27GB, measured on the built image (4.4GB -> 2.3GB after
# this). With HF_HUB_OFFLINE=1 at runtime only the `main` snapshot is
# consulted, so the converted file was dead weight and the model loaded
# through torch.load (pickle). Linking the safetensors into `main`, dropping
# the pickle and the hub's "no safetensors on main" marker leaves one copy
# that loads offline without unpickling anything. Verified with
# `--network none`: SentenceTransformer("BAAI/bge-m3") encodes from it.
for repo in sorted(cache.glob("models--*")):
    ref = repo / "refs" / "main"
    if not ref.is_file():
        continue
    main = repo / "snapshots" / ref.read_text().strip()
    pickled = main / "pytorch_model.bin"
    converted = [p for p in repo.glob("snapshots/*/model.safetensors") if p.parent != main]
    if (main / "model.safetensors").exists() or not converted:
        continue
    # Also covers a cache holding ONLY the converted file: without this link
    # `main` would have no weights at all and the offline load would fail.
    (main / "model.safetensors").symlink_to(os.path.relpath(converted[0].resolve(), main))
    (repo / ".no_exist" / main.name / "model.safetensors").unlink(missing_ok=True)
    if pickled.is_symlink():
        blob = pickled.resolve()
        pickled.unlink()
        # missing_ok: two snapshots can link the same blob, so a second pass
        # (or a re-run of this layer on a warm cache) finds it already gone.
        blob.unlink(missing_ok=True)
    print(f"[docker] {repo.name}: model.safetensors linked into main; no pickled copy left")

# The invariant, checked rather than assumed: every weight blob in the cache is
# reachable from the `main` snapshot, the only one read with HF_HUB_OFFLINE=1.
# A blob that is not (an unlinked conversion, an `.incomplete` download that
# never finished) is dead weight, so the build fails instead of shipping it.
orphans = []
for repo in sorted(cache.glob("models--*")):
    ref = repo / "refs" / "main"
    if not ref.is_file():
        continue
    main = repo / "snapshots" / ref.read_text().strip()
    reachable = {p.resolve() for p in main.rglob("*") if p.is_file()}
    orphans += [
        blob
        for blob in (repo / "blobs").iterdir()
        # exists(): a dangling entry (a blob unlinked above) has no size to stat.
        if blob.exists() and blob.stat().st_size > 50 * 2**20 and blob.resolve() not in reachable
    ]
if orphans:
    print(
        "ERROR: weight blobs the offline cache never reads: "
        + ", ".join(f"{b.parent.parent.name}/{b.name[:12]} ({b.stat().st_size >> 20}MB)" for b in orphans),
        file=sys.stderr,
    )
    sys.exit(1)

for repo, (revision, expected) in pins.items():
    with (repo / "snapshots" / revision / "model.safetensors").open("rb") as weights:
        found = hashlib.file_digest(weights, "sha256").hexdigest()
    if found != expected:
        print(f"ERROR: {repo.name}: weights are {found}, pinned {expected}", file=sys.stderr)
        sys.exit(1)
print("[docker] embedder and reranker weights match their pinned digests")
PY

# --- Docling's models ---
# The `document_sources` plugin reads PDFs with Docling. Its layout and table
# models come from Hugging Face on first use and its OCR weights from another
# host, written into site-packages; the image runs offline (HF_HUB_OFFLINE=1),
# as a user that cannot write there, on a read-only root. So every PDF failed
# in Docling and fell back to the plain-text reader: no tables, no headings,
# and a scan gave no text at all. They are baked here, into the tree the
# runtime stage copies, and DOCLING_ARTIFACTS_PATH points Docling at them.
#
# libgl1 and GLib: Docling's table model and RapidOCR import OpenCV, whose
# wheel links both. The runtime stage installs them as well; this copy is for
# the download and the check below.
#
# Skipped for ML_RUNTIME=remote: there is no torch for Docling to run on.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    [ "${ML_RUNTIME}" = "remote" ] || { \
        rm -f /etc/apt/apt.conf.d/docker-clean \
        && apt-get update \
        && apt-get install -y --no-install-recommends libgl1 libglib2.0-0t64; }

RUN mkdir -p /build/models/docling && [ "${ML_RUNTIME}" = "remote" ] || python - <<'PY'
import hashlib, shutil, sys
from pathlib import Path
site = Path("/install") / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
sys.path.insert(0, site.as_posix())
import huggingface_hub
from docling.utils.model_downloader import download_models

# The commit each repository is read at, and below the digest of every file the
# image keeps. Docling asks for `main` or for a tag, both of which move, and
# writes the OCR weights, from another host, without checking them.
REVISIONS = {
    "docling-project/docling-layout-heron": "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8",
    "docling-project/docling-layout-heron-onnx": "40bde044036bb181c130ddf6c51792187268748f",
    "docling-project/docling-models": "fc0f2d45e2218ea24bce5045f58a389aed16dc23",
    "docling-project/docling-form-field-classifier": "4f29a8a99a3fe1a549078e354df2dc5ef3c67466",
}
snapshot_download = huggingface_hub.snapshot_download


def pinned_download(repo_id, revision=None, **kwargs):
    if repo_id not in REVISIONS:
        sys.exit(f"ERROR: Docling asks for {repo_id}@{revision}, which has no pinned revision")
    return snapshot_download(repo_id=repo_id, revision=REVISIONS[repo_id], **kwargs)


huggingface_hub.snapshot_download = pinned_download

out = Path("/build/models/docling")
# The code and picture-classifier models serve options the reader leaves off.
download_models(
    output_dir=out, progress=False, with_layout=True, with_tableformer=True,
    with_code_formula=False, with_picture_classifier=False, with_rapidocr=True,
)
# Two copies nothing here loads, 303MB of 730: the layout model in ONNX form
# (onnxruntime is not in the locked set) and the `fast` table model (the reader
# keeps Docling's default, `accurate`).
for unused in (
    out / "docling-project--docling-layout-heron-onnx",
    out / "docling-project--docling-models" / "model_artifacts" / "tableformer" / "fast",
):
    shutil.rmtree(unused, ignore_errors=True)
EXPECTED = {
    "RapidOcr/PP-OCRv6_det_small.onnx":
        "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
    "RapidOcr/PP-OCRv6_det_small.pth":
        "fbdc74c97ea7b770ab22cbdc1bba01a52bdf1975efcf3442057356d622b05d54",
    "RapidOcr/PP-OCRv6_rec_small.onnx":
        "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
    "RapidOcr/PP-OCRv6_rec_small.pth":
        "0107b2ad694ccc9b1db7cf9ed3ffbc93d1795d9e08d9cf823127243a87bce516",
    "RapidOcr/ch_ppocr_mobile_v2.0_cls_mobile.onnx":
        "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
    "RapidOcr/ch_ptocr_mobile_v2.0_cls_mobile.pth":
        "bfe13860824b3365c0c7f7ccfcddc8ff11645c60051739ff18bc9913f60c98e1",
    "RapidOcr/ppocrv6_dict.txt":
        "b5f2bfe2bdd9448429e3e82b51c789775d9b42f2403d082b00662eb77e401c5d",
    "docling-project--docling-form-field-classifier/model.npz":
        "c892e73474ad722be16c007c92303bbfba87371a223e91eceafdb02e6e1110de",
    "docling-project--docling-layout-heron/config.json":
        "fdea30805ce2f5666b147fca941dcdd27ad468e27d6ed21902207d3da056a97d",
    "docling-project--docling-layout-heron/model.safetensors":
        "00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c",
    "docling-project--docling-layout-heron/preprocessor_config.json":
        "cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1",
    "docling-project--docling-models/config.json":
        "9c34024dc28ff47b75818f415e769809798c29bf9bde6f2ccc63a4acb62396d9",
    "docling-project--docling-models/model_artifacts/tableformer/accurate/tableformer_accurate.safetensors":
        "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9",
    "docling-project--docling-models/model_artifacts/tableformer/accurate/tm_config.json":
        "984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd",
}


def shipped(path):
    """Everything but the hub's bookkeeping and the repository's own paperwork."""
    return path.is_file() and ".cache" not in path.parts and path.suffix not in (".md", ".png") \
        and not path.name.startswith(".git")


found = {
    path.relative_to(out).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
    for path in out.rglob("*")
    if shipped(path)
}
# By content, not by name: a release of Docling or RapidOCR may rename a file it
# still ships. Bytes nobody listed, or listed ones that are gone, stop the build.
unknown = sorted(name for name, digest in found.items() if digest not in EXPECTED.values())
missing = sorted(name for name, digest in EXPECTED.items() if digest not in found.values())
if unknown or missing:
    for name in unknown:
        print(f"ERROR: {name}: {found[name]} is not a pinned digest", file=sys.stderr)
    for name in missing:
        print(f"ERROR: {name}: no file has its pinned digest {EXPECTED[name]}", file=sys.stderr)
    sys.exit(1)
size = sum(f.stat().st_size for f in out.rglob("*") if f.is_file())
print(f"[docker] cached Docling models: {size >> 20} MB in {out}")
PY

# The same pipeline options as the plugin's reader, with the network cut and an
# empty cache, on a scanned page: it loads the layout model, the table model and
# the OCR weights, so one that was not baked fails the build here and not the
# first document of a deployment, where the fallback would hide it.
RUN --network=none [ "${ML_RUNTIME}" = "remote" ] || \
    HOME=/tmp/docling-smoke HF_HOME=/tmp/docling-smoke/hf HF_HUB_OFFLINE=1 \
    DOCLING_ARTIFACTS_PATH=/build/models/docling python - <<'PY'
import sys
from pathlib import Path
site = Path("/install") / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
sys.path.insert(0, site.as_posix())
from docling.datamodel.base_models import InputFormat
from docling.datamodel.pipeline_options import PdfPipelineOptions
from docling.document_converter import DocumentConverter, PdfFormatOption
from PIL import Image, ImageDraw, ImageFont

page = Image.new("RGB", (1000, 260), "white")
ImageDraw.Draw(page).text((40, 90), "INVOICE 01234567897", fill="black", font=ImageFont.load_default(size=56))
pdf = Path("/tmp/docling-smoke.pdf")
page.save(pdf, "PDF")
options = PdfPipelineOptions(do_ocr=True, do_table_structure=True)
converter = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})
text = converter.convert(pdf).document.export_to_markdown()
if "01234567897" not in text.replace(" ", ""):
    print(f"ERROR: the baked Docling models did not read the page offline: {text!r}", file=sys.stderr)
    sys.exit(1)
print("[docker] Docling reads a scanned page offline with the baked models")
PY

# ============================================================
# Stage 2: the project's own distribution
# ============================================================
# Installed with --no-deps into a SEPARATE prefix, for one reason: the console
# script. `[project.scripts] baselith = baselith.core.cli.__main__:main` only exists on
# PATH if the distribution is installed, and the Helm chart's worker runs
# `baselith queue worker` while `baselith doctor` is the documented way to
# diagnose a deployment. A separate prefix keeps the 1.89GB dependency layer
# above cache-stable: this layer is a few tens of MB and is the only one a
# source change invalidates.
#
# The app still RUNS from /app, so this tree exists for its entry points, not
# to be imported — and the `rm -rf` below is what makes that true rather than
# merely intended. `pip install .` also materialises the whole baselith/
# package (facade, core and the bundled plugins) inside the prefix, and
# PYTHONPATH lists /install-app BEFORE /app, so which copy won depended on the
# working directory. Measured on the built image (0.x, before the namespace
# move, when the packages were still top-level `core` and `plugins`):
#
#   cwd=/      import core -> /install-app/lib/python3.12/site-packages/core
#   cwd=/app   import core -> the source tree copied into /app
#
# uvicorn runs from WORKDIR /app, so the API was always reading the right tree;
# the `baselith` console script invoked from anywhere else was not. That split
# matters because the CLI WRITES — `baselith plugin enable` rewrites
# configs/plugins.yaml — so a command run from the wrong directory would have
# edited a tree the API never reads. Deleting the package leaves /app as the
# only importable copy for every entry point, and takes ~25MB of duplicate
# source out of the image as a side effect. Since 1.0, core and plugins live
# under baselith/, so the whole baselith/ package goes: a half-deleted copy
# (facade left, core removed) would shadow /app/baselith and fail to import
# baselith.core at all.
#
# The dist-info stays: it is what `importlib.metadata` resolves the installed
# version from, and it carries the console script's entry point.
FROM deps AS app

COPY pyproject.toml README.md ./
# `baselith/` is the one top-level package: the public facade every downstream
# import goes through, the core and the bundled plugins. It is what
# `packages.find.include` selects, so the wheel built here needs it present.
COPY baselith/ baselith/
# The build itself needs these two: `[tool.setuptools] cmdclass` points
# build_py at build_support/scaffold_templates.py, which copies the `baselith
# init` starters out of templates/ into the wheel. Without them `pip install .`
# stopped at "No module named 'build_support'" before building anything.
COPY build_support/ build_support/
COPY templates/ templates/
RUN --mount=type=cache,target=/root/.cache/pip \
    PYTHONPATH=/install/lib/python3.12/site-packages \
    pip install --no-deps --prefix /install-app . \
    && PYTHONPATH=/install/lib/python3.12/site-packages:/install-app/lib/python3.12/site-packages \
       pip check \
    && rm -rf /install-app/lib/python3.12/site-packages/baselith \
    && test -x /install-app/bin/baselith

# ============================================================
# Stage 3: runtime (default target)
# ============================================================
FROM python:3.12-slim@sha256:d348349087e79cfc52b4a3eda389c62ff9cee8f71f01cafb9e0f4e3e7eb70c14 AS runtime

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    # No .pyc written at runtime: the tree is precompiled below, and the
    # production filesystem is read-only anyway (readOnlyRootFilesystem).
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONPATH=/install/lib/python3.12/site-packages:/install-app/lib/python3.12/site-packages:/app \
    PATH="/install/bin:/install-app/bin:${PATH}" \
    TRANSFORMERS_CACHE=/app/models \
    HF_HOME=/app/models \
    HUGGINGFACE_HUB_CACHE=/app/models \
    SENTENCE_TRANSFORMERS_HOME=/app/models \
    # The cache above is the WHOLE model set this image serves. Without this,
    # every in-process model load still asks the Hub whether `main` moved and
    # pulls a newer revision if it has: untested weights swapped under a
    # running deployment, a write into a cache that is read-only in
    # production, and an outbound call the egress policy has to allow. The
    # chart's TEI pods download their own models and are not affected.
    HF_HUB_OFFLINE=1 \
    # Docling's layout, table and OCR models, baked in the deps stage. Without
    # it Docling asks the Hub, which the line above forbids, and tries to write
    # its OCR weights into site-packages.
    DOCLING_ARTIFACTS_PATH=/app/models/docling \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    # Thread caps. torch and OpenBLAS size their pools from the number of CPUs
    # they can see, which is the HOST's count — not the container's CPU limit.
    # Left unset, every uvicorn worker starts a pool per core and they fight
    # each other for a fraction of a core. Raise them deliberately, together
    # with the pod's CPU request, if you profile a CPU-bound embedding path.
    OMP_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    # Silences the fork warning and the tokenizer's own thread pool, which is
    # useless work in a process that is already one worker of several.
    TOKENIZERS_PARALLELISM=false \
    # glibc opens up to 8 x cores malloc arenas as threads contend for the
    # heap, and a process with a thread pool (asyncio.to_thread, torch, the
    # tokenizers) ends up with a few hundred MB of fragmented, never-returned
    # arena memory that counts against the container limit. Two arenas is the
    # usual container setting; the cost is a little lock contention on a
    # path that is not this service's bottleneck. Honoured only by glibc,
    # which python:3.12-slim is.
    MALLOC_ARENA_MAX=2 \
    HOST=0.0.0.0 \
    PORT=8000 \
    WEB_CONCURRENCY=1

# --- Runtime user, created up front ---
# Everything below hands ownership over as it goes (`COPY --chown`, or a chown
# inside the RUN that created the files). A trailing `chown -R appuser:appuser
# /app /install /ms-playwright` is the one instruction that silently doubles an
# image: changing a file's owner copies it up out of its earlier layer, so the
# image carried a second copy of the dependencies and of the whole Chromium
# install. On `docker history` that single layer measured 3.14GB of a 9.04GB
# image.
RUN useradd --create-home --uid 1000 --shell /bin/bash appuser

# --- Dependencies ---
# Deliberately NOT owned by appuser: the process only reads them. Leaving them
# root-owned costs nothing, keeps them out of the duplication above, and means
# a compromised process cannot rewrite its own site-packages.
COPY --from=deps /install /install
COPY configs/plugin-requirements.txt configs/plugin-requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    if grep -Eq '^[[:space:]]*[^#[:space:]]' configs/plugin-requirements.txt; then \
        PYTHONPATH=/install/lib/python3.12/site-packages \
        pip install --prefix /install -r configs/plugin-requirements.txt; \
    fi
# The model cache IS written at runtime (HF_HOME=/app/models), so it is owned.
COPY --from=deps --chown=appuser:appuser /build/models /app/models

# --- OpenCV's shared libraries ---
# Docling's table model and RapidOCR import OpenCV, whose wheel links libGL and
# GLib even though nothing here has a display. In their own step and not in the
# browser's list below, because PDFs need them under BROWSER_RUNTIME=none too.
# An ARG ends with its stage, so ML_RUNTIME is declared again, same default.
ARG ML_RUNTIME="local"
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    [ "${ML_RUNTIME}" = "remote" ] || { \
        rm -f /etc/apt/apt.conf.d/docker-clean \
        && apt-get update \
        && apt-get install -y --no-install-recommends libgl1 libglib2.0-0t64; }

# --- Playwright's Chromium ---
# Above the source COPYs on purpose: this installs Chromium plus its apt
# packages (a 1.39GB layer, the largest single step) and depends on nothing but
# /install. Below them, a one-line code change invalidated it and the build
# reinstalled the whole browser. Ownership is set inside the same RUN that
# creates the files, so it adds no second copy.
#
# The apt packages are listed here instead of delegated to `playwright install
# --with-deps`. That flag installs Playwright's generic `chromium` set plus its
# `tools` set — sized for the full browser and for headed runs — and on Debian
# 13 that meant libcups2t64 (with avahi behind it), xvfb, xserver-common and
# X11 bitmap fonts: ~110 packages, of which the cups/avahi/xorg group alone
# carried 37 Debian CVEs with no fix available, in code nothing in this
# container can reach. The only binary installed is the headless shell (see
# `--only-shell` below); `ldd` on it names no libcups, and no X server can be
# used here (see below). So the list is Playwright's own `chromium` list for
# debian13 minus libcups2t64, and its `tools` list minus xvfb and
# xfonts-scalable. libasound2t64 stays: headless_shell links libasound.so.2
# directly and Playwright's launch preflight refuses to start without it
# (measured). Fonts are kept as Playwright ships them — Liberation for the
# metric-compatible Latin families, Noto Color Emoji, and the CJK/Thai
# fallbacks — because a screenshot of a page in those scripts is otherwise
# tofu. The apt cache mounts (and the docker-clean removal) are the same as in
# the deps stage; there is no trailing `rm -rf /var/lib/apt/lists/*` because a
# cache mount is not part of the layer in the first place.
#
# Two guards keep this list honest: Playwright's preflight at launch fails
# with the missing package by name, and `image_build` in ci.yml launches the
# browser in the built image on every PR that touches this file.
#
# `--only-shell` is worth 641MB, and the direction of that flag is the one
# thing here you should not take on trust — it was measured, and the obvious
# guess was backwards.
#
# `playwright install chromium` downloads TWO browsers: the full Chromium
# (641MB) and `chromium_headless_shell` (340MB). The natural assumption is that
# `launch(headless=True)` runs the full browser in headless mode and the shell
# is an opt-in for `channel="chromium-headless-shell"`. It is the other way
# round in this version: with no channel set, `headless=True` resolves to
# `/ms-playwright/chromium_headless_shell-*/chrome-linux/headless_shell`.
# Installing with `--no-shell` therefore broke every call site in the repo with
# "Executable doesn't exist" — verified by running it.
#
# So the unreachable binary is the FULL Chromium, and not only because nothing
# asks for it by name: it is what `headless=False` would launch, and headless
# is false nowhere that matters (baselith/plugins/browser_agent/tools.py hardcodes True,
# baselith/plugins/document_sources/web.py hardcodes True, baselith/core/config/scraper.py's
# `playwright_headless` defaults to it). More to the point it CANNOT work here
# — a headed browser needs a display, and no stage installs Xvfb or an X
# client, nor do the compose files or deploy/ provide one. Verified on the
# image that still had both binaries:
#
#   headless=True  -> page renders
#   headless=False -> BrowserType.launch: Target page, context or browser has
#                     been closed
#
# An operator who genuinely wants headed browsing needs a derived image that
# adds Xvfb anyway, and that image can drop this flag. Shipping the binary here
# only made the failure 641MB more expensive.
#
# BROWSER_RUNTIME, the browser counterpart of ML_RUNTIME above. `bundled`
# (default) is this layer as it has always been. `none` skips it entirely:
# no headless shell, none of its shared libraries, no fonts — 615MB measured
# on a built image — for a deployment that runs the browser agent nowhere, or
# runs it against a remote browser. The playwright Python package stays
# (the `web` extra needs it), and a `chromium.launch()` in such an image
# fails with Playwright's own "Executable doesn't exist" at call time, so
# disable `browser_agent` in configs/plugins.yaml alongside. Combined with
# `ML_RUNTIME=remote` this is the smallest image the file produces.
ARG BROWSER_RUNTIME="bundled"
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    case "${BROWSER_RUNTIME}" in \
      bundled) ;; \
      none) echo "[docker] BROWSER_RUNTIME=none: no Chromium, libraries or fonts in this image"; \
            mkdir -p /ms-playwright && chown appuser:appuser /ms-playwright; exit 0 ;; \
      *) echo "ERROR: BROWSER_RUNTIME must be 'bundled' or 'none', got '${BROWSER_RUNTIME}'" >&2; exit 1 ;; \
    esac \
    && rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get install -y --no-install-recommends \
        libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
        libcairo2 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 libnspr4 libnss3 \
        libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 libxdamage1 libxext6 \
        libxfixes3 libxkbcommon0 libxrandr2 \
        libfontconfig1 libfreetype6 fonts-liberation fonts-noto-color-emoji \
        fonts-unifont fonts-ipafont-gothic fonts-wqy-zenhei \
        fonts-tlwg-loma-otf fonts-freefont-ttf \
    && mkdir -p /ms-playwright \
    && python -m playwright install --only-shell chromium \
    && chown -R appuser:appuser /ms-playwright

# --- Console script (`baselith`) ---
COPY --from=app /install-app /install-app

# --- Application source ---
# Owned by appuser, because the app writes inside its own tree: it rewrites
# configs/plugins.yaml on every plugin enable/disable, and a plugin may persist
# state under its own directory.
COPY --chown=appuser:appuser backend.py ./
# Alembic config for the bare `alembic` CLI (`alembic downgrade`). The scripts
# themselves live in baselith/core/db/migrations (copied with baselith/ below); alembic.ini
# points there relative to itself, and the in-app ensure_schema() and
# `baselith db migrate` locate them through the package, not the cwd.
COPY --chown=appuser:appuser alembic.ini ./
COPY --chown=appuser:appuser baselith/ baselith/
COPY --chown=appuser:appuser configs/ configs/
# --- Maintenance scripts: an explicit allowlist, not the directory ---
# `COPY scripts/ scripts/` shipped the whole repository toolbox into the
# runtime image, including `scripts/reset_all.py`, `reset_analytics_db.py`,
# `reset_graphdb.py` and `reset_qdrant.py` — four scripts whose entire purpose
# is to drop the production data stores, sitting on the filesystem of the
# process that is exposed to the internet. It also shipped every CI gate
# (`check_*.py`), the plugin signing keys' tooling and the eval runners: build
# tooling that has no caller inside the container and only widens what an RCE
# can reach for.
#
# Nothing the image runs needs any of it. The API entrypoint is
# `uvicorn backend:app`, the worker is `baselith queue worker` (a console
# script from /install-app), and the migration Job runs `baselith db migrate`
# against baselith/core/db/migrations/, copied above. Verified by grepping
# baselith/core/, backend.py, the compose files and every Helm template for a reference
# to scripts/ — the only one was this COPY.
#
# The operational shell scripts (backup-db.sh, restore-db.sh, verify-backup.sh,
# prod-preflight.sh) are documented as running on the HOST against a checkout,
# not inside this container, so they stay out too.
#
# If something here ever does need a script, add that one file by name.
COPY --chown=appuser:appuser templates/ templates/

# --- Precompile the application bytecode ---
# pip already ships .pyc for site-packages, but the baselith/ tree (the facade
# included, which every import of the package runs first) arrives as source, so every worker — and every restart during a rolling deploy — would
# recompile them on boot. checked-hash .pyc files stay valid regardless of
# mtimes and are re-validated against the source, so a bind-mounted edit in
# development is never served from a stale cache.
RUN python -m compileall -q --invalidation-mode checked-hash \
    /app/backend.py /app/baselith

# --- Writable runtime directories ---
RUN mkdir -p data logs documents qdrant_data \
    && chown appuser:appuser /app data logs documents qdrant_data

# --- Debian security updates ---
# LAST, and the position is the whole point.
#
# The digest pin freezes the Debian package set as well as the interpreter, and
# Debian keeps publishing fixes against a frozen set. Refreshing the digest
# collects them only if upstream happened to rebuild, so a pin left alone
# accumulates distro CVEs until the post-push Trivy gate fails a release. The
# pin decides which base a build starts from; this decides that the build does
# not ship known holes in it.
#
# Two reasons it runs here rather than near the top of the stage:
#
#   * The Chromium step above installs ~60 apt packages, and an
#     upgrade placed before it can never reach them. On a FRESH build that
#     costs nothing — apt installs them from the archive with its security
#     updates already in, and either position upgrades the same 12 base
#     packages (measured). It costs something on a later release, where that
#     1.39GB Chromium layer comes from the build cache months old and its
#     packages are frozen at the day it was built; only an upgrade downstream
#     of it catches those.
#   * Docker keys a RUN's cache on the command string and the parent layer, not
#     on what the apt archive holds today. Near the top, the layer stayed
#     cached for as long as the base digest did, so the upgrade ran once and
#     never again — and everything below it (the 1.89GB dependency copy, the
#     1.39GB Chromium install) would have had to rebuild to force it. Here, the
#     source COPYs above already change on every release (semantic-release
#     rewrites baselith/core/_version.py), so this layer is rebuilt every release for
#     free, and it is the only one that is. Re-tagging an unchanged tree reuses
#     it, which is the honest limit of the arrangement.
#
# The interpreter is unaffected: python:3.12-slim compiles CPython from source
# into /usr/local, so apt owns no part of it.
#
# pip rides in the same layer, for the same reason. The base image ships pip
# 25.0.1 in /usr/local and that copy is the one runtime pip there is —
# `baselith plugin deps install` (baselith/core/marketplace/installer.py) runs
# `sys.executable -m pip` — so it cannot simply be removed. 25.0.1 carries five
# advisories fixed by 26.2.0 (CVE-2025-8869, CVE-2026-3219, CVE-2026-6357,
# CVE-2026-8643, CVE-2026-13346: symlink, archive and entry-point handling
# during wheel installation, and an index-driven arbitrary file write). The
# deps stage upgrades its own pip, but that stage's /usr/local never reaches
# this image. A floor rather than a pin, so it floats with the apt upgrade
# above: the floor records the last fixed version, the float collects the
# next one.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/var/lib/apt/lists,sharing=locked \
    --mount=type=cache,target=/root/.cache/pip \
    rm -f /etc/apt/apt.conf.d/docker-clean \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && pip install --upgrade "pip>=26.2.0"

USER appuser

EXPOSE 8000

# python, not curl: the runtime carries no shell utilities, and pulling one in
# for a healthcheck would widen the attack surface for nothing.
#
# --start-period is the fix for a container that was marked unhealthy while it
# was still perfectly fine: without it the retry budget (3 x 30s = 90s) starts
# counting at process start, and the boot can be slower than that. It runs the
# plugin loader and opens the DB/Redis pools, and a deployment that enables a
# plugin using memory or RAG additionally imports torch and sentence-transformers
# and loads the pre-cached embedder and reranker off disk. (The shipped plugin
# set loads none of the ML libraries at boot — measured: after the lifespan
# neither torch, transformers nor sentence_transformers is imported — so a
# default container is serving within seconds; the budget stays generous for
# the ML case and for a throttled pod.) On a slow boot that exceeds 90s the
# container flips to `unhealthy`, and an orchestrator configured to act on it
# restarts a process that was seconds from
# serving. During the start period a failing probe does not count against
# `--retries`; the FIRST success ends the period early, so a fast boot is not
# penalised by the generous budget.
#
# --start-interval polls every 5s during that window instead of every 30s, so a
# container that becomes healthy at t=12s is marked healthy at ~t=15s rather
# than waiting for the next 30s tick (Docker >= 25; ignored by older daemons).
HEALTHCHECK --interval=30s --timeout=10s --retries=3 \
    --start-period=300s --start-interval=5s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://localhost:{os.getenv(\"PORT\",\"8000\")}/health', timeout=8)" || exit 1

# --proxy-headers + FORWARDED_ALLOW_IPS: without them request.client.host behind
# a load balancer is the proxy's IP, collapsing per-IP rate limits, the
# failed-auth throttle and the admin lockout into ONE shared bucket. Trust is
# limited to the IPs listed in FORWARDED_ALLOW_IPS (uvicorn default 127.0.0.1);
# set it to your LB / ingress address(es).
# --no-server-header: drop the `Server: uvicorn` banner. nginx replaces it at
# the edge, but a pod behind a cloud LB or ingress that passes upstream headers
# through would otherwise advertise the exact server stack to every caller.
# --timeout-graceful-shutdown: bounded drain so SIGTERM with open SSE streams
# still runs lifespan cleanup before the orchestrator (k8s: a 30s grace)
# SIGKILLs. The default MUST match backend.py's
# `GRACEFUL_SHUTDOWN_TIMEOUT`, "30"` — it read 25 here, so the same variable
# meant two different drains depending on whether the app was started through
# this CMD or through `python backend.py`.
# WEB_CONCURRENCY: size to ~CPU cores in production; 1 worker means any
# CPU-bound work freezes the whole API. With WEB_CONCURRENCY>1 also set
# PROMETHEUS_MULTIPROC_DIR (e.g. /tmp/prometheus) so /metrics aggregates across
# workers instead of answering per-process — the Helm chart does this for you.
# This image pins OMP_NUM_THREADS/OPENBLAS_NUM_THREADS=1 above; outside it (a
# VM running `baselith run --workers N`) backend.py gives each worker
# CPUs / N threads unless those variables are already set.
# --timeout-keep-alive: uvicorn's 5s default is shorter than the idle timeout of
# the upstream keepalive pool of every common reverse proxy (nginx 60s, ALB 60s,
# Envoy 60s), so the proxy reuses sockets uvicorn already closed and surfaces
# sporadic 502s. Keep the app side *longer* than the proxy side.
# --limit-concurrency (UVICORN_LIMIT_CONCURRENCY, unset by default): load
# shedding. Above that many concurrent connections/tasks uvicorn answers 503
# immediately instead of queueing work until the client or the proxy times
# out — a fast, explicit "over capacity" the HPA and the proxy can act on,
# where unbounded queueing shows up as latency collapse across every request.
# --ws-max-size (UVICORN_WS_MAX_SIZE, 1 MiB): cap on one WebSocket message.
# uvicorn's own default is 16 MiB, parsed in memory before the chat handler's
# query-length check runs; the JSON body cap (MAX_REQUEST_SIZE_BYTES) never
# sees a WebSocket frame.
# The `${VAR:+...}` form adds the flag only when the variable is set, so an
# unset value passes nothing rather than an empty argument.
# UVICORN_LIMIT_MAX_REQUESTS (+ _JITTER, unset by default): recycle a worker
# after that many requests, the defence against slow memory growth. Honoured
# only with WEB_CONCURRENCY > 1 — the supervisor restarts the exited worker; a
# lone server process would just end the container — and ignored with a line on
# stderr otherwise. A non-integer value is ignored the same way, not handed to
# uvicorn to refuse at boot.
# UVICORN_ACCESS_LOG=false drops uvicorn's per-request line when a gateway
# already logs every request (on by default).
# PROMETHEUS_MULTIPROC_DIR: created if missing and emptied of the previous
# run's *.db files, here in the supervising process — a worker doing it would
# erase its siblings' metrics, and a restarted container (`docker restart`
# keeps its writable layer) would otherwise resume the old counters.
# The script is one instruction: the backslashes join its lines before the JSON
# is read (tests/unit/test_container_cmd.py runs it against a stand-in uvicorn).
CMD ["sh", "-c", "\
RECYCLE=; ACCESS=; \
case \"$UVICORN_LIMIT_MAX_REQUESTS\" in \
  '') ;; \
  0|*[!0-9]*) echo \"UVICORN_LIMIT_MAX_REQUESTS=$UVICORN_LIMIT_MAX_REQUESTS ignored: not a positive integer\" >&2 ;; \
  *) if [ \"${WEB_CONCURRENCY:-1}\" -gt 1 ] 2>/dev/null; then \
       RECYCLE=\"--limit-max-requests $UVICORN_LIMIT_MAX_REQUESTS\"; \
       case \"$UVICORN_LIMIT_MAX_REQUESTS_JITTER\" in \
         ''|0|*[!0-9]*) ;; \
         *) RECYCLE=\"$RECYCLE --limit-max-requests-jitter $UVICORN_LIMIT_MAX_REQUESTS_JITTER\" ;; \
       esac; \
     else \
       echo \"UVICORN_LIMIT_MAX_REQUESTS ignored: WEB_CONCURRENCY must be above 1 (a lone process has no supervisor to restart it)\" >&2; \
     fi ;; \
esac; \
case \"$UVICORN_ACCESS_LOG\" in 0|[Ff][Aa][Ll][Ss][Ee]|[Nn][Oo]|[Oo][Ff][Ff]) ACCESS=--no-access-log ;; esac; \
if [ -n \"$PROMETHEUS_MULTIPROC_DIR\" ]; then mkdir -p \"$PROMETHEUS_MULTIPROC_DIR\" && rm -f \"$PROMETHEUS_MULTIPROC_DIR\"/*.db; fi; \
exec uvicorn backend:app --host ${HOST:-0.0.0.0} --port ${PORT:-8000} --workers ${WEB_CONCURRENCY:-1} --proxy-headers --no-server-header --forwarded-allow-ips ${FORWARDED_ALLOW_IPS:-127.0.0.1} --timeout-graceful-shutdown ${GRACEFUL_SHUTDOWN_TIMEOUT:-30} --timeout-keep-alive ${UVICORN_KEEP_ALIVE:-75} --ws-max-size ${UVICORN_WS_MAX_SIZE:-1048576} ${UVICORN_LIMIT_CONCURRENCY:+--limit-concurrency $UVICORN_LIMIT_CONCURRENCY} $RECYCLE $ACCESS"]
