"""Decompose Markdown into independently classifiable atoms."""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256

from yourcontext.models import parse_frontmatter_doc

_COMMENT = re.compile(r"<!--\s*yourcontext:.*?-->", re.I | re.S)
_MARKER = re.compile(
    r"^[ \t]*(?:>[ \t]*)?(?:\.\.\.[ \t]*)?`?\[(?:tool_use:|Truncated\b)[^\]]*\].*$",
    re.I | re.M,
)
_INLINE_MARKER = re.compile(r"`?\[(?:tool_use:|Truncated\b)[^\]]*\]`?", re.I)
_HEADING = re.compile(r"^#{1,6}\s+(.+?)(?:\s+#+)?$")
_LIST = re.compile(r"^(?:[-+*]|\d+[.)])\s+(.+)")
_FENCE = re.compile(r"^(`{3,}|~{3,})")
_TABLE_RULE = re.compile(r":?-+:?")
_SENTENCE_END = re.compile(r"""[.?!]+["'”’)\]]*(?=\s|$)""")
_ABBREVIATION = re.compile(r"\b(?:e\.g|i\.e|dr|mr|mrs|ms|vs|etc|[a-z](?:\.[a-z])+)\.$", re.I)
_CLAUSE = re.compile(r"(?:https?://|www\.)\S+|[;—]", re.I)
_MAX_CODE_BYTES = 4096


@dataclass(frozen=True)
class RawAtom:
    atom_idx: int
    text: str
    heading: str
    has_code: bool = False
    has_table: bool = False
    is_claim: bool = False
    claim_kind: str | None = None
    paragraph_group: int = 0


def compute_atom_handle(vault_salt: str, doc_id: str, unit_idx: int, atom_idx: int) -> str:
    key = f"{vault_salt}:{doc_id}:{unit_idx}:{atom_idx}".encode()
    return f"UNIT-{sha256(key).hexdigest()[:8]}"


def _is_word_char(ch: str) -> bool:
    return ch == "_" or ch.isalnum()


def _with_context(context: str, text: str) -> str:
    if not context:
        return text
    if not text:
        return context
    if context.isascii() and text.isascii():
        ctx_low = context.lower()
        txt_low = text.lower()
        n_ctx = len(ctx_low)
        n_txt = len(txt_low)
        start = 0
        while True:
            pos = txt_low.find(ctx_low, start)
            if pos == -1:
                return f"{context}: {text}"
            left_ok = pos == 0 or not _is_word_char(txt_low[pos - 1])
            end = pos + n_ctx
            right_ok = end == n_txt or not _is_word_char(txt_low[end])
            if left_ok and right_ok:
                return text
            start = pos + 1
    if not re.search(rf"(?<!\w){re.escape(context)}(?!\w)", text, re.I):
        return f"{context}: {text}"
    return text


def atomize_claim(statement: str, *, subject: str, kind: str) -> RawAtom:
    text = _with_context(subject.strip(), statement.strip())
    return RawAtom(0, text, "", is_claim=True, claim_kind=kind)


def _clauses(sentence: str) -> Iterator[str]:
    start = 0
    if len(sentence) > 120:
        for match in _CLAUSE.finditer(sentence):
            if match.group() in (";", "—"):
                if part := sentence[start : match.start()].strip():
                    yield part
                start = match.end()
    if tail := sentence[start:].strip():
        yield tail


def _prose(paragraph: str) -> Iterator[str]:
    start = 0
    for end in _SENTENCE_END.finditer(paragraph):
        if end.group() == "." and _ABBREVIATION.search(
            paragraph, max(start, end.end() - 16), end.end()
        ):
            continue
        yield from _clauses(paragraph[start : end.end()].strip())
        start = end.end()
    yield from _clauses(paragraph[start:].strip())


def _table_start(lines: list[str], index: int) -> bool:
    if "|" not in lines[index] or index + 1 >= len(lines):
        return False
    rule = lines[index + 1].strip()
    return "|" in rule and all(
        _TABLE_RULE.fullmatch(cell.strip()) for cell in rule.strip("|").split("|")
    )


def _code_end(lines: list[str], index: int, fence: str) -> int:
    index += 1
    while index < len(lines):
        line = lines[index].strip()
        index += 1
        if line.startswith(fence) and not line.strip(fence[0]):
            break
    return index


def _bounded_code(block: str, fence: str) -> str:
    encoded = block.encode("utf-8")
    if len(encoded) > _MAX_CODE_BYTES:
        if len(fence) > _MAX_CODE_BYTES // 3:
            return fence[:3] + "\n…\n" + fence[:3]
        suffix = "\n…\n" + fence
        prefix = encoded[: _MAX_CODE_BYTES - len(suffix.encode("utf-8"))]
        block = prefix.decode("utf-8", errors="ignore").rstrip() + suffix
    return block


def atomize_unit_text(
    text: str, *, heading: str = "", keep_code_blocks: bool = True
) -> list[RawAtom]:
    if text.startswith(("---", "\ufeff---")):
        _, body = parse_frontmatter_doc(text)
    else:
        body = text.removeprefix("\ufeff")
    if "<!--" in body:
        body = _COMMENT.sub("", body)
    if "[" in body:
        body = _INLINE_MARKER.sub("", _MARKER.sub("", body))
    lines = body.splitlines()
    atoms: list[RawAtom] = []
    group = 0
    index = 0

    def emit(content: str, *, code: bool = False, table: bool = False) -> None:
        atoms.append(
            RawAtom(
                len(atoms), content, heading, has_code=code, has_table=table, paragraph_group=group
            )
        )

    while index < len(lines):
        line = lines[index].strip()
        if not line:
            index += 1
            continue
        if title := _HEADING.match(line):
            heading = title[1]
            index += 1
            continue
        if fence := _FENCE.match(line):
            start = index
            index = _code_end(lines, index, fence[1])
            if keep_code_blocks:
                emit(_bounded_code("\n".join(lines[start:index]), fence[1]), code=True)
        elif _table_start(lines, index):
            header = lines[index : index + 2]
            index += 2
            start = index
            while index < len(lines) and "|" in lines[index]:
                if _FENCE.match(lines[index].strip()) or _table_start(lines, index):
                    break
                index += 1
            for row in range(start, max(start + 1, index), 5):
                emit("\n".join(header + lines[row : min(row + 5, index)]), table=True)
        else:
            item = _LIST.match(line)
            paragraph = [item[1] if item else line]
            index += 1
            while index < len(lines):
                following = lines[index].strip()
                if (
                    not following
                    or (item and not lines[index][0].isspace())
                    or _HEADING.match(following)
                    or _LIST.match(following)
                    or _FENCE.match(following)
                    or _table_start(lines, index)
                ):
                    break
                paragraph.append(following)
                index += 1
            content = " ".join(paragraph)
            if item:
                emit(_with_context(heading, content))
            else:
                for clause in _prose(content):
                    emit(clause)
        group += 1
    return atoms
