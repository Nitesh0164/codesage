"""Encryption keys for the tests.

DUMMY, TEST-ONLY VALUES - not secrets. A Fernet key is 32 bytes in URL-safe
base64; these are built from 32 readable characters each, so nobody can
mistake one for a real key and no random-looking text sits in the file.

A Fernet key is two keys in one: the first 16 bytes sign (HMAC), the last
16 bytes encrypt (AES). BOTH halves must differ between two test keys. If
only the last byte differed, the keys would share their signing half: a
value written with one key would pass the integrity check of the other,
and the "wrong key" tests would then depend on whether the garbage that
AES produces happens to end in valid padding (about 1 time in 256).
Keys from ``generate_key()`` are random in both halves.
"""

import base64


def _key(number: int) -> str:
    label = f"dummy-sign-key-{number}dummy-encr-key-{number}".encode("ascii")
    assert len(label) == 32
    return base64.urlsafe_b64encode(label).decode("ascii")


DUMMY_KEY = _key(1)
DUMMY_OLD_KEY = _key(2)
DUMMY_OTHER_KEY = _key(3)
