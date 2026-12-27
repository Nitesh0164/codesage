"""Print a new encryption key: ``uv run poe new-encryption-key``.

The key is created here, on your machine, from the operating system's
random source, and printed once. It is not stored anywhere and not sent
anywhere. Put it into ``.env`` as ``TOKEN_ENCRYPTION_KEYS``.

It encrypts the GitHub tokens of signed-in users in the database. Whoever
has the key AND a copy of the database can read those tokens; without the
key the stored values are useless. Losing the key loses nothing but
convenience: every user simply has to sign in again.

This command reads no settings and touches no database.
"""

import sys

from app.auth.token_cipher import generate_key


def main() -> None:
    out = sys.stdout.write
    out("New encryption key (shown once, stored nowhere):\n\n")
    out(f"  {generate_key()}\n\n")
    out("First key ever: put it into .env as\n")
    out("  TOKEN_ENCRYPTION_KEYS=<the key>\n")
    out("Replacing a key: put the new one in FRONT of the old one,\n")
    out("  TOKEN_ENCRYPTION_KEYS=<new key>,<old key>\n")
    out("restart the API and the worker, run\n")
    out("  uv run poe rotate-encryption-keys\n")
    out("and then remove the old key.\n")
    out("Keep it out of chats, tickets and the repository.\n")


if __name__ == "__main__":
    main()
