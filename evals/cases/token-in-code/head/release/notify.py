"""Tells the team about a new release."""

from typing import Protocol

CHAT_TOKEN = "{{FAKE_TOKEN}}"


class Chat(Protocol):
    def post(self, text: str, *, token: str) -> None: ...


def announce(chat: Chat, version: str) -> None:
    chat.post(f"Version {version} is out.", token=CHAT_TOKEN)
