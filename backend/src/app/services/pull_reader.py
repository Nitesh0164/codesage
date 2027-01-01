"""Reads a pull request from GitHub and leaves of it what may be reviewed.

    1. the pull request: open, and at which commits
    2. the list of its files
    3. which of them are looked at, and whether that is small enough
    4. each of those files at exactly that commit, and its patch
    5. the changed lines with a little around them, without secrets

**Before every request to GitHub, ``still_allowed`` is asked** (by ``GitHubPulls``),
also between two pages of a list. A consent can be withdrawn while this runs;
nothing more is fetched then (``PermissionEndedError``).

Everything stays in memory. Nothing of it is stored or logged: log lines have
ids, counts and our own words.

Parsing and the search for secrets are work for the processor (seconds, for a
large file), so they run in a thread. Otherwise the whole worker would stand
still.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field

import structlog

from app.github.pulls import (
    GITHUB_MAX_FILES,
    GitHubPulls,
    Missing,
    NotText,
    PullChanged,
    PullFileEntry,
    PullState,
    StillAllowed,
    TooManyFiles,
)
from app.github.pulls import TooLarge as FileTooLarge
from app.github.tokens import InstallationToken
from app.models import RunEnd
from app.repositories.run_processing import RunTarget
from app.review.context import FileContext, build_context
from app.review.diff import ChangedFile, FileStatus, Rejected, is_safe_path, parse_file
from app.review.filters import (
    PrLimits,
    PullFile,
    Selection,
    Skip,
    TooLarge,
    is_secret_file,
    looks_generated,
    select_files,
)

log = structlog.get_logger(__name__)

# A larger file is hardly written by hand.
MAX_FILE_BYTES = 400_000
# Of one file, with the lines around the changes. It has to fit into one call to
# the model together with the instructions (LLM_MAX_INPUT_TOKENS_PER_CALL).
MAX_CONTEXT_BYTES = 6_000
# A renamed file, for example.
NOTHING_CHANGED = "nothing_changed"
# Somebody may push while the list is read. Not for ever.
ATTEMPTS = 3


@dataclass(frozen=True)
class PreparedFile:
    change: ChangedFile = field(repr=False)
    # The whole file, NOT redacted. It may stay on this machine only.
    text: str = field(repr=False)
    # What may be sent.
    context: FileContext = field(repr=False)


@dataclass(frozen=True)
class PreparedReview:
    target: RunTarget
    pull: PullState
    files: tuple[PreparedFile, ...]
    # How many changed files were not looked at, by reason.
    skipped: Mapping[str, int]


class PullReader:
    def __init__(self, pulls: GitHubPulls, limits: PrLimits) -> None:
        self._pulls = pulls
        self._limits = limits

    async def open_pull(
        self, token: InstallationToken, target: RunTarget, still_allowed: StillAllowed
    ) -> PullState | RunEnd:
        pull = await self._pulls.get_pull(
            token,
            github_repository_id=target.github_repository_id,
            number=target.pull_request_number,
            still_allowed=still_allowed,
        )
        return pull if pull.state == "open" else RunEnd.PULL_REQUEST_CLOSED

    async def list_files(
        self,
        token: InstallationToken,
        target: RunTarget,
        pull: PullState,
        still_allowed: StillAllowed,
    ) -> tuple[PullState, list[PullFileEntry]] | RunEnd:
        """The files, and the commits they belong to: a later push may have come
        in between, then it is the newer ones."""
        for _ in range(ATTEMPTS):
            files = await self._pulls.list_files(
                token,
                github_repository_id=target.github_repository_id,
                number=target.pull_request_number,
                pull=pull,
                max_files=GITHUB_MAX_FILES,
                still_allowed=still_allowed,
            )
            if isinstance(files, TooManyFiles):
                return RunEnd.TOO_LARGE
            if not isinstance(files, PullChanged):
                return pull, files
            newer = await self.open_pull(token, target, still_allowed)
            if isinstance(newer, RunEnd):
                return newer
            pull = newer
        return RunEnd.KEPT_CHANGING

    async def read_other(
        self,
        token: InstallationToken,
        target: RunTarget,
        pull: PullState,
        path: str,
        still_allowed: StillAllowed,
    ) -> str | None:
        """A file the change does not touch, at the same commit. NOT redacted. None:
        there is none, or it is no text or too large. ``path`` may be anything."""
        if not is_safe_path(path) or is_secret_file(path):
            return None
        text = await self._pulls.get_file(
            token,
            github_repository_id=target.github_repository_id,
            path=path,
            ref=pull.head_sha,
            max_bytes=MAX_FILE_BYTES,
            still_allowed=still_allowed,
        )
        return text if isinstance(text, str) else None

    async def prepare(
        self,
        token: InstallationToken,
        target: RunTarget,
        pull: PullState,
        entries: list[PullFileEntry],
        still_allowed: StillAllowed,
    ) -> PreparedReview | RunEnd:
        by_path = {entry.path: entry for entry in entries}
        selection = await asyncio.to_thread(_select, entries, self._limits)
        if isinstance(selection, TooLarge):
            log.info(
                "pull_request_too_large",
                review_run_id=target.run_id,
                limit=selection.limit.value,
                actual=selection.actual,
                allowed=selection.allowed,
            )
            return RunEnd.TOO_LARGE
        skipped = _reasons(selection)

        files: list[PreparedFile] = []
        for wanted in selection.review:
            entry = by_path[wanted.path]
            change = await asyncio.to_thread(_parse, entry)
            if isinstance(change, Rejected):
                _count(skipped, change.reason.value)
                continue
            if not change.hunks:
                _count(skipped, NOTHING_CHANGED)
                continue
            text = await self._pulls.get_file(
                token,
                github_repository_id=target.github_repository_id,
                path=change.path,
                ref=pull.head_sha,
                max_bytes=MAX_FILE_BYTES,
                still_allowed=still_allowed,
            )
            if not isinstance(text, str):
                _count(skipped, _WHY_NO_TEXT[type(text)])
                continue
            prepared = await asyncio.to_thread(_prepare, change, text)
            if isinstance(prepared, str):
                _count(skipped, prepared)
                continue
            files.append(prepared)

        log.info(
            "pull_request_read",
            review_run_id=target.run_id,
            files=len(files),
            skipped=dict(sorted(skipped.items())),
        )
        if not files:
            return RunEnd.NOTHING_TO_REVIEW
        return PreparedReview(target, pull, tuple(files), dict(skipped))


_WHY_NO_TEXT = {
    NotText: "not_text",
    FileTooLarge: "file_too_large",
    # The list names it and the commit does not have it: not to be trusted.
    Missing: "missing",
}


def _select(entries: list[PullFileEntry], limits: PrLimits) -> Selection | TooLarge:
    return select_files([_size_of(entry) for entry in entries], limits)


def _size_of(entry: PullFileEntry) -> PullFile:
    return PullFile(
        path=entry.path,
        previous_path=entry.previous_path,
        removed=entry.status is FileStatus.REMOVED,
        changed_lines=entry.additions + entry.deletions,
        patch_bytes=0 if entry.patch is None else len(entry.patch.encode("utf-8")),
    )


def _parse(entry: PullFileEntry) -> ChangedFile | Rejected:
    return parse_file(
        path=entry.path,
        previous_path=entry.previous_path,
        status=entry.status.value,
        patch=entry.patch,
        additions=entry.additions,
        deletions=entry.deletions,
    )


def _prepare(change: ChangedFile, text: str) -> PreparedFile | str:
    if looks_generated(text):
        return Skip.GENERATED.value
    context = build_context(change, text, max_bytes=MAX_CONTEXT_BYTES)
    if isinstance(context, Rejected):
        return context.reason.value
    if not context.hunks:
        # Not even the first change fits.
        return "change_too_large"
    return PreparedFile(change, text, context)


def _reasons(selection: Selection) -> dict[str, int]:
    found: dict[str, int] = {}
    for _, reason in selection.skipped:
        _count(found, reason.value)
    return found


def _count(counts: dict[str, int], reason: str) -> None:
    counts[reason] = counts.get(reason, 0) + 1
