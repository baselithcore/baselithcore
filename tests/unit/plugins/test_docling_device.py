"""The PDF reader keeps Docling off Apple's GPU, where its layout model fails."""

import sys
from enum import Enum
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from baselith.plugins.document_sources.readers.docling import read_pdf_with_docling


class _Status(Enum):
    SUCCESS = "success"
    FAILURE = "failure"


class _AcceleratorOptions:
    """Docling's rule: the argument, then ``DOCLING_DEVICE``, then ``auto``."""

    def __init__(self, device: str | None = None) -> None:
        import os

        self.device = device or os.environ.get("DOCLING_DEVICE", "auto")


@pytest.fixture
def used_device(monkeypatch: pytest.MonkeyPatch):
    """Read a PDF through a fake Docling and return the device it was given."""
    seen: list[str] = []

    class _Converter:
        def __init__(self, format_options: dict[str, SimpleNamespace]) -> None:
            options = format_options["pdf"].pipeline_options
            seen.append(options.accelerator_options.device)

        def convert(self, path: Path) -> SimpleNamespace:
            return SimpleNamespace(status=_Status.FAILURE)

    modules: dict[str, dict[str, object]] = {
        "docling": {},
        "docling.datamodel": {},
        "docling.datamodel.accelerator_options": {
            "AcceleratorOptions": _AcceleratorOptions
        },
        "docling.datamodel.base_models": {
            "ConversionStatus": _Status,
            "InputFormat": SimpleNamespace(PDF="pdf"),
        },
        "docling.datamodel.pipeline_options": {
            "PdfPipelineOptions": lambda: SimpleNamespace(
                accelerator_options=_AcceleratorOptions()
            )
        },
        "docling.document_converter": {
            "DocumentConverter": _Converter,
            "PdfFormatOption": SimpleNamespace,
        },
    }
    for name, attributes in modules.items():
        module = ModuleType(name)
        module.__dict__.update(attributes)
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.delenv("DOCLING_DEVICE", raising=False)

    def read(platform: str, configured: str | None = None) -> str:
        monkeypatch.setattr(sys, "platform", platform)
        if configured is not None:
            monkeypatch.setenv("DOCLING_DEVICE", configured)
        assert read_pdf_with_docling(Path("report.pdf")) is None
        return seen[-1]

    return read


def test_macos_reads_on_the_cpu(used_device) -> None:
    assert used_device("darwin") == "cpu"


def test_a_blank_setting_on_macos_counts_as_unset(used_device) -> None:
    assert used_device("darwin", " ") == "cpu"


def test_other_systems_leave_the_choice_to_docling(used_device) -> None:
    assert used_device("linux") == "auto"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_an_explicit_device_wins(used_device, platform: str) -> None:
    assert used_device(platform, "mps") == "mps"
