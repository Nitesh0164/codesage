"""The only code that talks to GitHub.

Everything else asks this package for what it needs (an installation token,
later: pull request files, review comments). Routes never call GitHub
directly, and no other package imports ``githubkit``.

App private key, App JWTs and installation tokens never leave this package
in a form that can be printed: they are wrapped in types whose ``repr`` shows
nothing, and no function here logs or returns them as plain text by accident.
"""

import os

# githubkit takes ``httpx2`` if that is installed, and it is: the OpenAI SDK brings
# it along. Which packages happen to be there must not decide which library talks
# to GitHub, and the tests only know how to stand in for ``httpx``. Read when
# githubkit is imported, and every import of it comes after this one.
os.environ["GITHUBKIT_HTTPX2_DISABLE_FLAG"] = "1"
