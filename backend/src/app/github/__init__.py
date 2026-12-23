"""The only code that talks to GitHub.

Everything else asks this package for what it needs (an installation token,
later: pull request files, review comments). Routes never call GitHub
directly, and no other package imports ``githubkit``.

App private key, App JWTs and installation tokens never leave this package
in a form that can be printed: they are wrapped in types whose ``repr`` shows
nothing, and no function here logs or returns them as plain text by accident.
"""
