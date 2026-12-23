"""Smoke tests: prove the package is installed and the layer skeleton exists.

They fail if the build backend is misconfigured (``import app`` breaks) or if
a layer package is renamed or removed.
"""

import importlib
import re

import pytest

import app

LAYERS = (
    "api",
    "services",
    "repositories",
    "models",
    "llm",
    "github",
    "jobs",
    "cli",
    "migrations",
    "core",
)


def test_version_comes_from_package_metadata() -> None:
    assert re.fullmatch(r"\d+\.\d+\.\d+", app.__version__)


@pytest.mark.parametrize("layer", LAYERS)
def test_layer_package_is_importable_and_documented(layer: str) -> None:
    module = importlib.import_module(f"app.{layer}")

    assert module.__doc__, f"app.{layer} must explain its layer rule"
