"""What the model may ask for while it reviews: to read, and nothing else.

There is no tool that writes, approves, merges, opens an address or runs a program.
Whatever a text in the repository talks the model into, this is all it can do.

- **The arguments are not trusted.** The model wrote them, perhaps because a comment
  in the code told it to. Whatever they are, ``run`` answers: with a result, or with
  one of a few fixed sentences.
- **Paths are checked before anything is fetched**, with the rule of ``filters``: a
  file with secrets is never read. That a file is missing and that it may not be read
  by this installation is the same answer.
- **Secrets are removed from the whole file, then it is cut**, as in ``context``. The
  search looks through the result of that, so nobody can find out a secret by asking
  for its beginning.
- **What comes back is data.** It stands between two marks with a random word in them
  that a text in the repository cannot know. Outside of them are only our own words.
- **The record has no content**: which tool, which file and lines, and a hash.
"""

import asyncio
import hashlib
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.llm.types import ToolCall, ToolSpec
from app.review.context import clean_rows, lines_of
from app.review.filters import Skip, why_skipped
from app.review.findings import Finding, Source
from app.review.redaction import redact
from app.review.static_analysis import AnalysisResult
from app.services.pull_reader import PreparedFile, PreparedReview

MAX_OUTPUT_BYTES = 4_000
MAX_LINES = 120
MAX_FETCHES = 5
MAX_MATCHES = 20
MAX_ARGUMENT_CHARS = 4_000
MAX_SEARCH_CHARS = 200
# A longer line is left out. Otherwise one line could take the place of all others.
MAX_LINE_BYTES = 1_000
# Of the output, for the marks and our own sentences.
_RESERVED_BYTES = 700
_MAX_RANGES = 10

_MARKER = re.compile(r"[A-Za-z0-9_\-]{16,64}")
# The other reasons only say that a file is not worth a review. It may be read.
_NEVER_READ = frozenset({Skip.BAD_PATH, Skip.SENSITIVE_FILE, Skip.KEY_IN_PATH})
_PYTHON = (".py", ".pyi", ".pyw")

Fetch = Callable[[str], Awaitable[str | None]]


class ToolName(StrEnum):
    GET_DIFF = "get_diff"
    READ_FILE = "read_file"
    SEARCH_REPO = "search_repo"
    RUN_LINTER = "run_linter"
    RUN_SECURITY_SCAN = "run_security_scan"
    # The model asked for something else. Its word for it is not kept.
    UNKNOWN = "unknown"


class ToolEnd(StrEnum):
    OK = "ok"
    # A result, but not all of it.
    CUT = "cut"
    UNKNOWN_TOOL = "unknown_tool"
    BAD_ARGUMENTS = "bad_arguments"
    NOT_ALLOWED = "not_allowed"
    NOT_CHANGED = "not_changed"
    NOT_FOUND = "not_found"
    NO_SUCH_LINE = "no_such_line"
    TOO_MANY_FILES = "too_many_files"
    FAILED = "failed"


_ANSWERS = {
    ToolEnd.UNKNOWN_TOOL: "There is no such tool.",
    ToolEnd.BAD_ARGUMENTS: "These arguments do not fit the tool.",
    ToolEnd.NOT_ALLOWED: "This file may not be read.",
    ToolEnd.NOT_CHANGED: "This is not one of the changed files under review.",
    ToolEnd.NOT_FOUND: "There is no such file.",
    ToolEnd.NO_SUCH_LINE: "The file has fewer lines than that.",
    ToolEnd.TOO_MANY_FILES: (
        f"No more files can be read: {MAX_FETCHES} other files are the limit."
    ),
    ToolEnd.FAILED: "This did not work. Go on without it.",
}


@dataclass(frozen=True)
class ToolRecord:
    """What is stored about a call. ``path`` only if there is such a file: anything
    else would be a text that the model made up."""

    name: ToolName
    path: str | None
    line_start: int | None
    line_end: int | None
    output_sha256: str
    end: ToolEnd


@dataclass(frozen=True)
class ToolOutcome:
    # For the model.
    output: str = field(repr=False)
    record: ToolRecord


# --- What the model has to send -------------------------------------------------------


class _Input(BaseModel):
    """No limits in the schema: not every one is allowed there in strict mode. They
    are checked here, and written in the descriptions."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _PathInput(_Input):
    path: str = Field(description="Path in the repository, as in the diff.")


class _LinesInput(_PathInput):
    start_line: int = Field(description="First line, from 1.")
    end_line: int = Field(description="Last line, included.")


class _SearchInput(_Input):
    text: str = Field(
        description=f"The exact text, on one line, 2 to {MAX_SEARCH_CHARS} characters."
    )


def _spec(name: ToolName, description: str, model: type[_Input]) -> ToolSpec:
    schema = model.model_json_schema()
    properties = {
        key: {name: value for name, value in one.items() if name != "title"}
        for key, one in schema["properties"].items()
    }
    return ToolSpec(
        name.value,
        description,
        {
            "type": "object",
            "properties": properties,
            "required": schema["required"],
            "additionalProperties": False,
        },
    )


_INPUTS: Mapping[ToolName, type[_Input]] = {
    ToolName.GET_DIFF: _PathInput,
    ToolName.READ_FILE: _LinesInput,
    ToolName.SEARCH_REPO: _SearchInput,
    ToolName.RUN_LINTER: _PathInput,
    ToolName.RUN_SECURITY_SCAN: _PathInput,
}
_DESCRIPTIONS: Mapping[ToolName, str] = {
    ToolName.GET_DIFF: (
        "The changes in one changed file with the lines around them. Line numbers are"
        " those of the new version."
    ),
    ToolName.READ_FILE: (
        f"Lines of a file at the reviewed commit, at most {MAX_LINES} at once. At most"
        f" {MAX_FETCHES} files that are not part of the change can be read in one"
        " review. Files with secrets cannot be read."
    ),
    ToolName.SEARCH_REPO: (
        "Finds a text in the changed files and in the files already read with"
        " read_file, NOT in the rest of the repository: no match does not mean that it"
        " is nowhere. Plain text, no regular expression; upper and lower case differ."
        f" At most {MAX_MATCHES} lines."
    ),
    ToolName.RUN_LINTER: "What the linter ruff found in one changed file (real bugs).",
    ToolName.RUN_SECURITY_SCAN: (
        "What the security scanner bandit found in one changed file."
    ),
}
_SPECS = tuple(_spec(name, _DESCRIPTIONS[name], _INPUTS[name]) for name in _INPUTS)


# --- The tools ------------------------------------------------------------------------


class _NoResultError(Exception):
    def __init__(self, end: ToolEnd) -> None:
        super().__init__(end.value)
        self.end = end


@dataclass(frozen=True)
class _Found:
    """``note`` is ours and stands outside of the marks."""

    lines: Sequence[str] = field(repr=False)
    note: str
    path: str | None = None
    first: int | None = None
    last: int | None = None
    is_cut: bool = False


class Toolbox:
    """The tools for one review. It remembers what was read, so there is one for
    each review and no other.

    ``fetch`` gives the text of a file at the reviewed commit, or None if there is
    none for us. Whether this may be asked at all is checked in there. If it raises,
    the model only learns that it did not work.
    """

    def __init__(
        self,
        prepared: PreparedReview,
        analysis: AnalysisResult,
        fetch: Fetch,
        *,
        marker: str,
    ) -> None:
        if _MARKER.fullmatch(marker) is None:
            raise ValueError("the marker has to be a random word of 16 to 64 letters")
        self._changed = {file.change.path: file for file in prepared.files}
        self._analysis = analysis
        self._fetch = fetch
        self._marker = marker
        self._fetches = 0
        # Without secrets. None: there is no such file.
        self._read: dict[str, tuple[str, ...] | None] = {}
        # One call at a time: two could fetch the same file, or one too many.
        self._lock = asyncio.Lock()

    @property
    def specs(self) -> tuple[ToolSpec, ...]:
        return _SPECS

    async def lines_of(self, path: str) -> tuple[str, ...]:
        """The lines of a changed file, without secrets. Line 1 comes first."""
        if path not in self._changed:
            raise ValueError("not a changed file")
        async with self._lock:
            return await self._text_of(path)

    async def run(self, call: ToolCall) -> ToolOutcome:
        """Never raises, unless it is cancelled."""
        name = _name_of(call.name)
        async with self._lock:
            try:
                found = await self._run(name, _arguments(name, call.arguments))
                output = self._wrapped(found)
            except _NoResultError as error:
                return _failed(name, error.end)
            except Exception:
                # Also from `fetch`. Its text stays here: it may know too much.
                return _failed(name, ToolEnd.FAILED)
        end = ToolEnd.CUT if found.is_cut else ToolEnd.OK
        return ToolOutcome(
            output,
            ToolRecord(name, found.path, found.first, found.last, _hash(output), end),
        )

    async def _run(self, name: ToolName, arguments: _Input) -> _Found:
        if isinstance(arguments, _SearchInput):
            return await self._search(arguments.text)
        assert isinstance(arguments, _PathInput)  # noqa: S101  (see _INPUTS)
        if isinstance(arguments, _LinesInput):
            return await self._lines(arguments)
        file = self._changed.get(arguments.path)
        if file is None:
            raise _NoResultError(ToolEnd.NOT_CHANGED)
        if name is ToolName.GET_DIFF:
            return await asyncio.to_thread(_diff, file)
        source = Source.RUFF if name is ToolName.RUN_LINTER else Source.BANDIT
        return await asyncio.to_thread(self._findings, file.change.path, source)

    async def _lines(self, wanted: _LinesInput) -> _Found:
        if not 1 <= wanted.start_line <= wanted.end_line:
            raise _NoResultError(ToolEnd.BAD_ARGUMENTS)
        lines = await self._text_of(wanted.path)
        if wanted.start_line > len(lines):
            raise _NoResultError(ToolEnd.NO_SUCH_LINE)
        end = min(wanted.end_line, len(lines))
        last = min(end, wanted.start_line + MAX_LINES - 1)
        shown = [
            f"{number:>6} {lines[number - 1]}"
            for number in range(wanted.start_line, last + 1)
        ]
        shown = await asyncio.to_thread(_that_fit, shown)
        last = wanted.start_line + len(shown) - 1
        note = f"Lines {wanted.start_line} to {last} of {len(lines)}."
        if last < end:
            note += f" Not all that you asked for: go on with start_line {last + 1}."
        return _Found(
            shown,
            note,
            path=wanted.path,
            first=wanted.start_line,
            last=last,
            is_cut=last < end,
        )

    async def _search(self, text: str) -> _Found:
        if not 2 <= len(text.strip()) <= len(text) <= MAX_SEARCH_CHARS or "\n" in text:
            raise _NoResultError(ToolEnd.BAD_ARGUMENTS)
        for path in self._changed:
            await self._text_of(path)
        matches = await asyncio.to_thread(self._matches, text)
        shown = await asyncio.to_thread(_that_fit, matches[:MAX_MATCHES])
        is_cut = len(shown) < len(matches)
        note = f"{len(shown)} lines, in the changed files and the files already read."
        if is_cut:
            note += " There are more: search for something longer."
        return _Found(shown, note, is_cut=is_cut)

    def _matches(self, text: str) -> list[str]:
        """One more than are shown, to know that there are more."""
        matches: list[str] = []
        # The changed files first, whatever was read before them.
        for path in dict.fromkeys([*self._changed, *self._read]):
            for number, line in enumerate(self._read[path] or (), start=1):
                if text in line:
                    matches.append(f"{path}:{number}: {line}")
                    if len(matches) > MAX_MATCHES:
                        return matches
        return matches

    def _findings(self, path: str, source: Source) -> _Found:
        found = [
            _as_line(finding)
            for finding in self._analysis.findings
            if finding.path == path and finding.source is source
        ]
        shown = _that_fit(found)
        note = f"{len(found)} findings."
        if len(shown) < len(found):
            note += f" Only the first {len(shown)} are shown."
        if source in self._analysis.failed or path in self._analysis.unread:
            # Nothing found is not the same as nothing there.
            note += " The tool could not read everything, so there may be more."
        return _Found(shown, note, path=path, is_cut=len(shown) < len(found))

    # --- Files ---

    async def _text_of(self, path: str) -> tuple[str, ...]:
        if path not in self._read:
            changed = self._changed.get(path)
            if changed is not None:
                self._read[path] = await asyncio.to_thread(_clean_changed, changed)
            else:
                self._read[path] = await self._other(path)
        lines = self._read[path]
        if lines is None:
            raise _NoResultError(ToolEnd.NOT_FOUND)
        return lines

    async def _other(self, path: str) -> tuple[str, ...] | None:
        if why_skipped(path) in _NEVER_READ:
            raise _NoResultError(ToolEnd.NOT_ALLOWED)
        if self._fetches >= MAX_FETCHES:
            raise _NoResultError(ToolEnd.TOO_MANY_FILES)
        # Before the request: one that fails was one as well.
        self._fetches += 1
        text = await self._fetch(path)
        if text is None:
            return None
        return await asyncio.to_thread(_clean, path, text)

    # --- The output ---

    def _wrapped(self, found: _Found) -> str:
        # It cannot be in there, unless somebody can guess. Then it is no mark.
        body = "\n".join(found.lines).replace(self._marker, "?")
        return f"{found.note}\n<<<DATA {self._marker}\n{body}\n{self._marker} DATA>>>"


def _name_of(name: str) -> ToolName:
    try:
        return ToolName(name)
    except ValueError:
        return ToolName.UNKNOWN


def _arguments(name: ToolName, arguments: str) -> _Input:
    if name not in _INPUTS:
        raise _NoResultError(ToolEnd.UNKNOWN_TOOL)
    if len(arguments) <= MAX_ARGUMENT_CHARS:
        try:
            return _INPUTS[name].model_validate_json(arguments)
        except (ValidationError, ValueError):
            # Also half a character in it, which is no JSON.
            pass
    raise _NoResultError(ToolEnd.BAD_ARGUMENTS)


def _failed(name: ToolName, end: ToolEnd) -> ToolOutcome:
    output = f"Error: {_ANSWERS[end]}"
    return ToolOutcome(output, ToolRecord(name, None, None, None, _hash(output), end))


def _hash(output: str) -> str:
    return hashlib.sha256(output.encode("utf-8", "replace")).hexdigest()


def _clean(path: str, text: str) -> tuple[str, ...]:
    is_python = path.lower().endswith(_PYTHON)
    clean = redact("\n".join(lines_of(text)), is_python=is_python).text
    return tuple(line.rstrip("\r") for line in clean.split("\n")) if text else ()


def _clean_changed(file: PreparedFile) -> tuple[str, ...]:
    """With the eyes of ``context``, which also looks at the old version: if the
    change removes the BEGIN of a private key, nothing in the new version says any
    more what the other lines are."""
    rows, _ = clean_rows(file.change, lines_of(file.text))
    return tuple(row.text.rstrip("\r") for row in rows if row.number is not None)


def _diff(file: PreparedFile) -> _Found:
    context = file.context
    lines = lines_of(context.text)
    shown = _that_fit(lines)
    note = "The changes with the lines around them."
    if len(shown) < len(lines):
        note += " Cut at the end: read the rest with read_file."
    if context.omitted:
        ranges = ", ".join(
            f"{one.first}-{one.last}" for one in context.omitted[:_MAX_RANGES]
        )
        more = " and more" if len(context.omitted) > _MAX_RANGES else ""
        note += f" Changes left out because of their size: lines {ranges}{more}."
    return _Found(
        shown,
        note,
        path=file.change.path,
        is_cut=len(shown) < len(lines) or bool(context.omitted),
    )


def _as_line(finding: Finding) -> str:
    return (
        f"lines {finding.line}-{finding.end_line}: {finding.rule},"
        f" {finding.severity.value}, confidence {finding.confidence:.2f}:"
        f" {finding.message}"
    )


def _that_fit(lines: Sequence[str]) -> list[str]:
    """Whole lines from the start, as many as there is room for.

    Everything that leaves comes through here. So secrets are looked for once more:
    there should be none left.
    """
    lines = redact("\n".join(lines)).text.split("\n") if lines else []
    room = MAX_OUTPUT_BYTES - _RESERVED_BYTES
    shown: list[str] = []
    for line in lines:
        size = len(line.encode("utf-8", "replace")) + 1
        if size > MAX_LINE_BYTES:
            # Its beginning has the number, or the path.
            line = f"{line[:40]}... [line too long to be shown]"
            size = len(line.encode("utf-8", "replace")) + 1
        if size > room:
            break
        room -= size
        shown.append(line)
    return shown
