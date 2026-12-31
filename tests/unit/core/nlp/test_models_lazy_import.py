"""Importing baselith.core.nlp must not import the sentence-transformers stack.

baselith.core.nlp sits on the app's import path (baselith.core.api.lifespan ->
baselith.core.services.indexing -> baselith.core.nlp); a module-scope sentence_transformers
import cost every process start ~2.2 s and ~3 000 modules.
"""

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]

_PROBE = """
import sys
import baselith.core.nlp.models
heavy = [m for m in ("sentence_transformers", "transformers", "torch", "sklearn")
         if m in sys.modules]
print(",".join(heavy))
"""


def test_import_loads_no_ml_stack() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _PROBE],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    loaded = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
    assert loaded == "", f"baselith.core.nlp.models eagerly imported: {loaded}"


_SPACY_PROBE = """
import sys
import baselith.core.nlp
print("spacy" in sys.modules)
from baselith.core.nlp.spacy_utils import get_spacy_pipeline
print(get_spacy_pipeline().lang, "spacy" in sys.modules)
"""

_FAKE_SPACY = """
class _Pipeline:
    lang = "stand-in"
    def has_pipe(self, name): return name == "senter"
def load(name): return _Pipeline()
"""


def test_spacy_is_imported_at_first_use_only(tmp_path: Path) -> None:
    """spaCy brings torch with it: a process that reads no document pays for neither.

    A stand-in on the path, so that the test means something where spaCy is not installed.
    """
    (tmp_path / "spacy").mkdir()
    (tmp_path / "spacy" / "__init__.py").write_text(_FAKE_SPACY)
    (tmp_path / "spacy" / "language.py").write_text("class Language: ...")
    path = os.pathsep.join([str(tmp_path), str(REPO_ROOT)])
    result = subprocess.run(
        [sys.executable, "-c", _SPACY_PROBE],
        cwd=REPO_ROOT,
        env=os.environ | {"PYTHONPATH": path, "ENABLE_SPACY_DOCUMENTS": "true"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.split() == ["False", "stand-in", "True"], result.stdout


def test_model_classes_resolve_lazily_as_attributes() -> None:
    import baselith.core.nlp.models as models

    sentence_transformer = models.SentenceTransformer
    cross_encoder = models.CrossEncoder

    # Either both resolve (the [rag] extra is installed) or both are None.
    assert (sentence_transformer is None) == (cross_encoder is None)


def test_unknown_attribute_still_raises() -> None:
    import baselith.core.nlp.models as models

    try:
        models.does_not_exist
    except AttributeError:
        return
    raise AssertionError("expected AttributeError")
