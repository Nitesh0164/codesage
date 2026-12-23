"""CodeSage backend.

Layers, in the only allowed call direction:

    api -> services -> repositories -> models

``llm`` is the only package that talks to OpenAI. ``core`` holds settings,
logging and error handling that every layer may use.
"""

from importlib.metadata import version

# Single source of truth: the version is read from the installed package
# metadata, which uv builds from pyproject.toml. It is never typed twice.
__version__ = version("codesage-backend")
