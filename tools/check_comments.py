"""Ratchet code comment counts across Python, shell, and TypeScript/JavaScript files."""

from __future__ import annotations

import argparse
import ast
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tokenize
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

TOOL_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BASELINE_REL_PATH = "tools/comment-baseline.json"
DEFAULT_BASELINE_PATH = TOOL_ROOT / DEFAULT_BASELINE_REL_PATH
TS_SCANNER_SCRIPT = TOOL_ROOT / "tools" / "scan_ts_comments.mjs"
DEFAULT_TYPESCRIPT_PATH = (
    TOOL_ROOT / "apps" / "web" / "node_modules" / "typescript" / "lib" / "typescript.js"
)

SKIP_DEPENDENCY_AND_CACHE_DIRS = frozenset(
    {
        ".git",
        ".mypy_cache",
        ".next",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "node_modules",
    }
)

SKIP_PREFIXES = (
    ".cache/",
    ".run/",
    ".turbo/",
    "apps/desktop/src-tauri/target/",
    "apps/web/.next/",
    "apps/web/.run/",
    "apps/web/.turbo/",
    "apps/web/blob-report/",
    "apps/web/build/",
    "apps/web/coverage/",
    "apps/web/dist/",
    "apps/web/node_modules/",
    "apps/web/playwright-report/",
    "apps/web/test-results/",
    "backend/src/trading_max/synthesis/_pi/node_modules/",
    "benchmarks/",
    "blob-report/",
    "build/",
    "contracts/",
    "coverage/",
    "dist/",
    "htmlcov/",
    "hub/backend/src/trading_max/synthesis/_pi/node_modules/",
    "node_modules/",
    "outputs/",
    "playwright-report/",
    "runtime/",
    "snapshots/",
    "target/",
    "test-results/",
)

SKIP_EXACT_FILES = frozenset(
    {
        "apps/web/lib/api-schema.ts",
        "apps/web/next-env.d.ts",
        "apps/web/workspace/global-market-geometry.ts",
    }
)

LOCK_FILE_NAMES = frozenset(
    {
        "Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "uv.lock",
        "yarn.lock",
    }
)

LOCK_FILE_SUFFIXES = (".lock", ".lock.json")

PYTHON_EXTENSIONS = frozenset({".py"})
SHELL_EXTENSIONS = frozenset({".sh", ".bash", ".zsh"})
TS_JS_EXTENSIONS = frozenset({".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"})
SQL_EXTENSIONS = frozenset({".sql"})

LANGUAGE_BY_EXTENSION: dict[str, str] = {
    ".py": "python",
    ".sh": "shell",
    ".bash": "shell",
    ".zsh": "shell",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "jsx",
}

SHELL_METACHARS = frozenset({" ", "\t", "\r", "\n", "|", "&", ";", "(", ")", "<", ">"})
SHELL_SHEBANG_RE = re.compile(
    rb"^#![ \t]*(?:/usr/bin/env(?:[ \t]+-S)?[ \t]+|/[^\s]+/)(?:ba|z|da|k|a)?sh(?:[ \t]|$)"
)
PEP263_ENCODING_RE = re.compile(
    r"^(?:-\*-[ \t]*coding[:=][ \t]*[-_.a-zA-Z0-9]+[ \t]*-\*-|"
    r"coding[:=][ \t]*[-_.a-zA-Z0-9]+|"
    r"vim:[ \t]*set[ \t]+fileencoding=[-_.a-zA-Z0-9]+[ \t]*:?)$"
)
BUNDLER_KV_CLAUSE_RE = re.compile(
    r"^(?:"
    r'webpackChunkName[ \t]*:[ \t]*(?:"[A-Za-z0-9._/@~\[\]-]+"|\'[A-Za-z0-9._/@~\[\]-]+\')|'
    r"(?:webpackIgnore|turbopackIgnore)[ \t]*:[ \t]*(?:true|false)|"
    r'webpackFetchPriority[ \t]*:[ \t]*(?:"(?:high|low|auto)"|\'(?:high|low|auto)\')'
    r")$"
)
BUNDLER_FLAG_CLAUSE_RE = re.compile(r"^(?:@vite-ignore|#__PURE__)$")
PYTHON_CHAINED_COMMENT_SPLIT_RE = re.compile(r"[ \t]+#[ \t]*")

_RUFF_CODE = r"[A-Z]{1,8}[0-9]{1,5}"
_RUFF_CODE_LIST = rf"{_RUFF_CODE}(?:(?:[ \t]*,[ \t]*|[ \t]+){_RUFF_CODE})*"
_TYPE_CODE = r"[A-Za-z][A-Za-z0-9_-]*"
_TYPE_CODE_LIST = rf"{_TYPE_CODE}(?:[ \t]*,[ \t]*{_TYPE_CODE})*"
_PYRIGHT_VAL = r"(?:true|false|none|warning|error|information)"
_PYRIGHT_OPT = rf"(?:strict|basic|standard|off|[A-Za-z][A-Za-z0-9_]*[ \t]*=[ \t]*{_PYRIGHT_VAL})"
_MYPY_VAL = r'(?:[A-Za-z0-9._/:+-]+|"[A-Za-z0-9._,/:+-]+")'
_MYPY_OPT = (
    rf"(?:(?:strict|[a-z][a-z0-9]*(?:[-_][a-z0-9]+)+)(?:[ \t]*=[ \t]*{_MYPY_VAL})?|"
    rf"[a-z][a-z0-9_-]*[ \t]*=[ \t]*{_MYPY_VAL})"
)
_PYLINT_CODE = r"(?:[a-z][a-z0-9-]*|[CRWEFI][0-9]{4})"
_PYLINT_CODE_LIST = rf"{_PYLINT_CODE}(?:[ \t]*,[ \t]*{_PYLINT_CODE})*"
_ESLINT_RULE = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z][a-z0-9-]*(?:/[a-z][a-z0-9-]*)*"
_ESLINT_RULE_LIST = rf"{_ESLINT_RULE}(?:[ \t]*,[ \t]*{_ESLINT_RULE})*"
_SHELLCHECK_CODE = r"SC[0-9]{4}(?:-SC[0-9]{4})?"
_SHELLCHECK_ITEM = (
    rf"(?:disable=(?:{_SHELLCHECK_CODE}(?:,{_SHELLCHECK_CODE})*|all)|"
    r"enable=(?:[a-z][a-z0-9-]*(?:,[a-z][a-z0-9-]*)*|all)|"
    r"source=[^\s#]+|"
    r"source-path=[^\s#]+|"
    r"shell=(?:sh|bash|dash|ksh|busybox|bats)|"
    r"external-sources=(?:true|false)|"
    r"extended-analysis=(?:true|false))"
)
_SPDX_ATOM = r"\(*[A-Za-z0-9][A-Za-z0-9.:+-]*\)*"
SPDX_IDENTIFIER_LINE_RE = re.compile(
    rf"^(?i:SPDX-License-Identifier):[ \t]*{_SPDX_ATOM}"
    rf"(?:[ \t]+(?:AND|OR|WITH)[ \t]+{_SPDX_ATOM})*$"
)
SPDX_LICENSE_META_LINE_RE = re.compile(
    r"^(?:"
    r"(?i:SPDX-(?:FileCopyrightText|FileContributor)):[ \t]*\S[^\r\n]*|"
    r"(?i:Copyright)[ \t]+(?:\([cC]\)|©)(?:[ \t]+\d{4}(?:[ \t]*[-–,][ \t]*\d{4})*)?[ \t]+\S[^\r\n]*|"
    r"(?i:Copyright)[ \t]+\d{4}(?:[ \t]*[-–,][ \t]*\d{4})*[ \t]+\S[^\r\n]*|"
    r"(?i:Licensed)[ \t]+(?i:under)[ \t]+(?i:the)[ \t]+[A-Za-z0-9][^\r\n]*"
    r")$"
)
_TS_REFERENCE_ATTR = (
    r'(?:path|types|lib|no-default-lib|resolution-mode)=(?:"[^"\r\n]+"|\'[^\'\r\n]+\')'
)


@dataclass(frozen=True)
class DirectiveRule:
    """Explicit allow-list rule for a bare non-counted directive comment."""

    name: str
    families: frozenset[str]
    pattern: re.Pattern[str]


PYTHON_ONLY = frozenset({"python"})
SHELL_ONLY = frozenset({"shell"})
JS_ONLY = frozenset({"js"})

DIRECTIVE_RULES: tuple[DirectiveRule, ...] = (
    DirectiveRule(
        "noqa",
        PYTHON_ONLY,
        re.compile(rf"^(?i:noqa)(?:[ \t]*:[ \t]*{_RUFF_CODE_LIST})?$"),
    ),
    DirectiveRule(
        "type-ignore",
        PYTHON_ONLY,
        re.compile(rf"^type:[ \t]*ignore(?:\[[ \t]*{_TYPE_CODE_LIST}[ \t]*\])?$"),
    ),
    DirectiveRule(
        "pyright",
        PYTHON_ONLY,
        re.compile(
            rf"^pyright:[ \t]*(?:ignore(?:\[[ \t]*{_TYPE_CODE_LIST}[ \t]*\])?|"
            rf"{_PYRIGHT_OPT}(?:[ \t]*,[ \t]*{_PYRIGHT_OPT})*)$"
        ),
    ),
    DirectiveRule(
        "mypy",
        PYTHON_ONLY,
        re.compile(rf"^mypy:[ \t]*{_MYPY_OPT}(?:[ \t]*,[ \t]*{_MYPY_OPT})*$"),
    ),
    DirectiveRule(
        "pragma-no-cover",
        PYTHON_ONLY,
        re.compile(r"^(?i:pragma:[ \t]*no[ \t]+cover)$"),
    ),
    DirectiveRule("fmt", PYTHON_ONLY, re.compile(r"^fmt:[ \t]*(?:off|on|skip)$")),
    DirectiveRule(
        "isort",
        PYTHON_ONLY,
        re.compile(r"^isort:[ \t]*(?:skip|skip_file|off|on|split|dont-add-imports)$"),
    ),
    DirectiveRule(
        "ruff",
        PYTHON_ONLY,
        re.compile(
            rf"^ruff:[ \t]*(?:noqa(?:[ \t]*:[ \t]*{_RUFF_CODE_LIST})?|"
            r"isort:[ \t]*(?:skip|skip_file|off|on|split)|"
            r"format:[ \t]*(?:off|on|skip)|"
            rf"(?:enable|disable)(?:[ \t]*:[ \t]*{_RUFF_CODE_LIST})?)$"
        ),
    ),
    DirectiveRule(
        "pylint",
        PYTHON_ONLY,
        re.compile(
            rf"^pylint:[ \t]*(?:skip-file|"
            rf"(?:disable|enable|disable-next|disable-line)[ \t]*[=:][ \t]*{_PYLINT_CODE_LIST})$"
        ),
    ),
    DirectiveRule(
        "eslint",
        JS_ONLY,
        re.compile(
            rf"^eslint-(?:disable(?:-next-line|-line)?|enable)(?:[ \t]+{_ESLINT_RULE_LIST})?$"
        ),
    ),
    DirectiveRule(
        "ts-expect-error",
        JS_ONLY,
        re.compile(r"^@ts-expect-error$"),
    ),
    DirectiveRule(
        "prettier-ignore",
        JS_ONLY,
        re.compile(r"^prettier-ignore(?:-start|-end)?$"),
    ),
    DirectiveRule(
        "coverage-ignore",
        JS_ONLY,
        re.compile(
            r"^(?:c8[ \t]+ignore[ \t]+(?:next(?:[ \t]+[0-9]+)?|start|stop|file)|"
            r"istanbul[ \t]+ignore[ \t]+(?:next|if|else|file))$"
        ),
    ),
    DirectiveRule(
        "shellcheck",
        SHELL_ONLY,
        re.compile(rf"^shellcheck(?:[ \t]+{_SHELLCHECK_ITEM})+$"),
    ),
)

TS_REFERENCE_RE = re.compile(rf"^///[ \t]*<reference(?:[ \t]+{_TS_REFERENCE_ATTR})+[ \t]*/>$")


@dataclass(frozen=True)
class RawComment:
    """Single parsed comment token prior to directive filtering."""

    path: str
    line: int
    end_line: int
    language: str
    family: str
    kind: str
    text: str
    start: int
    end: int
    style: str
    is_header: bool = False
    at_file_start: bool = False
    jsx_wrapper_id: int | None = None


@dataclass(frozen=True)
class JsFileScan:
    """Per-file JS/TS scan metadata calculated inside Node on raw UTF-16 text."""

    comments: list[RawComment]
    jsx_wrappers: tuple[tuple[int, int], ...]
    clean_lines: frozenset[int]


@dataclass(frozen=True)
class CountedComment:
    """Comment counted toward a file's baseline."""

    path: str
    line: int
    end_line: int
    language: str
    kind: str
    text: str


@dataclass(frozen=True)
class ScanSummary:
    """Aggregated counts across a repository scan."""

    files_scanned: int
    counts_by_file: dict[str, int]
    comments: list[CountedComment]
    removable_lines: int
    removable_lines_by_file: dict[str, int]
    excluded_directives_by_rule: dict[str, int]
    excluded_directives_by_file: dict[str, int]
    python_docstrings: int
    python_docstring_lines: int
    python_docstrings_by_file: dict[str, int]
    sql_comments: int
    sql_comment_lines: int
    sql_comments_by_file: dict[str, int]


def should_skip_path(rel_path: str) -> bool:
    """Return whether *rel_path* is generated, vendored, lockfile, or build output."""
    normalized = rel_path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    if not normalized or normalized == ".":
        return True
    if normalized in SKIP_EXACT_FILES:
        return True
    if normalized.startswith(SKIP_PREFIXES):
        return True
    parts = normalized.split("/")
    if any(part in SKIP_DEPENDENCY_AND_CACHE_DIRS for part in parts[:-1]):
        return True
    name = parts[-1]
    return name in LOCK_FILE_NAMES or name.endswith(LOCK_FILE_SUFFIXES)


def has_shell_shebang(path: Path) -> bool:
    """Return whether an extensionless file starts with a POSIX/bash/zsh shebang."""
    try:
        with path.open("rb") as stream:
            first_line = stream.readline(256).rstrip(b"\r\n")
    except OSError:
        return False
    return SHELL_SHEBANG_RE.match(first_line) is not None


def _mark_header_comments(source: str, comments: list[RawComment]) -> list[RawComment]:
    if not comments:
        return comments
    cursor = 1 if source.startswith("\ufeff") else 0
    still_header = True
    marked: list[RawComment] = []
    for item in comments:
        is_header = still_header and source[cursor : item.start].strip() == ""
        if is_header:
            cursor = item.end
        else:
            still_header = False
        marked.append(
            RawComment(
                path=item.path,
                line=item.line,
                end_line=item.end_line,
                language=item.language,
                family=item.family,
                kind=item.kind,
                text=item.text,
                start=item.start,
                end=item.end,
                style=item.style,
                is_header=is_header,
                at_file_start=item.start == 0,
                jsx_wrapper_id=item.jsx_wrapper_id,
            )
        )
    return marked


def strip_comment_delimiters(text: str, family: str, style: str) -> str:
    """Extract trimmed interior body of a comment token."""
    if family in {"python", "shell"}:
        return text[1:].strip()
    if style == "shebang":
        return text[2:].strip()
    if style == "line":
        return text[2:].strip()
    inner = text[2:-2] if text.endswith("*/") and len(text) >= 4 else text[2:]
    lines = []
    for raw_line in inner.splitlines():
        cleaned = raw_line.strip()
        if cleaned.startswith("*"):
            cleaned = cleaned[1:].strip()
        if cleaned:
            lines.append(cleaned)
    return "\n".join(lines).strip()


def _is_bundler_magic(body: str) -> bool:
    if not body:
        return False
    clauses = [clause.strip() for clause in body.split(",")]
    if not clauses or any(not clause or "\n" in clause for clause in clauses):
        return False
    return all(
        BUNDLER_KV_CLAUSE_RE.fullmatch(clause) or BUNDLER_FLAG_CLAUSE_RE.fullmatch(clause)
        for clause in clauses
    )


def _has_balanced_parens(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _is_spdx_license_body(body: str) -> bool:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        if SPDX_IDENTIFIER_LINE_RE.fullmatch(line):
            expr = line.split(":", 1)[1]
            if not _has_balanced_parens(expr):
                return False
            continue
        if " -- " in line or not SPDX_LICENSE_META_LINE_RE.fullmatch(line):
            return False
    return True


def _match_family_rule(family: str, segment: str) -> str | None:
    if not segment or "\n" in segment:
        return None
    for rule in DIRECTIVE_RULES:
        if family in rule.families and rule.pattern.fullmatch(segment):
            return rule.name
    return None


def match_directive(comment: RawComment) -> str | None:
    """Return the matched allow-list directive rule name, or None if counted."""
    if comment.line == 1 and comment.at_file_start and comment.text.startswith("#!"):
        return "shebang"
    if (
        comment.family == "js"
        and comment.style == "line"
        and TS_REFERENCE_RE.fullmatch(comment.text.strip())
    ):
        return "ts-reference"

    body = strip_comment_delimiters(comment.text, comment.family, comment.style)
    if (
        comment.family == "python"
        and comment.line in {1, 2}
        and comment.kind == "full-line"
        and PEP263_ENCODING_RE.fullmatch(body)
    ):
        return "encoding"
    if comment.family == "js" and comment.style == "block" and _is_bundler_magic(body):
        return "bundler-magic"
    if comment.is_header and comment.kind == "full-line" and _is_spdx_license_body(body):
        return "spdx-license"

    matched = _match_family_rule(comment.family, body)
    if matched is not None:
        return matched

    if comment.family == "python" and "#" in body:
        segments = PYTHON_CHAINED_COMMENT_SPLIT_RE.split(body)
        if len(segments) > 1:
            rules = [_match_family_rule("python", segment.strip()) for segment in segments]
            if all(rule is not None for rule in rules):
                return rules[0]
    return None


def _line_offsets(text: str) -> list[int]:
    offsets = [0]
    for line in text.splitlines(keepends=True):
        offsets.append(offsets[-1] + len(line))
    return offsets


def scan_python_source(rel_path: str, raw_bytes: bytes) -> tuple[list[RawComment], str, int, int]:
    """Extract Python comments via tokenize and count AST docstrings separately."""
    comments: list[RawComment] = []
    encoding = "utf-8"
    tokens = list(tokenize.tokenize(io.BytesIO(raw_bytes).readline))
    for token in tokens:
        if token.type == tokenize.ENCODING:
            encoding = token.string
            break
    decoded = raw_bytes.decode(encoding, errors="replace")
    offsets = _line_offsets(decoded)

    for token in tokens:
        if token.type != tokenize.COMMENT:
            continue
        text = token.string.rstrip("\r\n")
        line_no, col = token.start
        kind = "full-line" if token.line[:col].strip() == "" else "trailing"
        line_start = offsets[line_no - 1] if line_no - 1 < len(offsets) else len(decoded)
        start = line_start + col
        end = start + len(text)
        comments.append(
            RawComment(
                path=rel_path,
                line=line_no,
                end_line=line_no,
                language="python",
                family="python",
                kind=kind,
                text=text,
                start=start,
                end=end,
                style="hash",
            )
        )

    docstrings, docstring_lines = count_python_docstrings(decoded, rel_path)
    return _mark_header_comments(decoded, comments), decoded, docstrings, docstring_lines


def count_python_docstrings(source: str, filename: str = "<string>") -> tuple[int, int]:
    """Return (docstring_count, docstring_line_count) for Python source."""
    tree = ast.parse(source, filename=filename)
    count = 0
    lines = 0
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not node.body:
            continue
        first = node.body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            count += 1
            start_line = first.lineno
            end_line = first.end_lineno or start_line
            lines += end_line - start_line + 1
    return count, lines


_ANSI_C_SIMPLE_ESCAPES: dict[str, str] = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


@dataclass
class _ShellFrame:
    mode: str
    paren_depth: int = 0
    in_dquote: bool = False
    at_word_start: bool = True
    in_double_bracket: bool = False
    expect_regex_rhs: bool = False
    in_regex_rhs: bool = False
    regex_paren_depth: int = 0


@dataclass(frozen=True)
class _PendingHeredoc:
    delimiter: str
    strip_tabs: bool
    quoted: bool
    in_backtick: bool = False


def _skip_line_continuations(
    source: str,
    index: int,
    line_no: int,
    line_start: int,
) -> tuple[int, int, int]:
    length = len(source)
    while index + 1 < length and source[index] == "\\" and source[index + 1] == "\n":
        index += 2
        line_no += 1
        line_start = index
    return index, line_no, line_start


def _decode_ansi_c_escape(source: str, index: int) -> tuple[str, int]:
    length = len(source)
    esc = source[index]
    simple = _ANSI_C_SIMPLE_ESCAPES.get(esc)
    if simple is not None:
        return simple, index + 1
    if "0" <= esc <= "7":
        end = index
        while end < length and end - index < 3 and "0" <= source[end] <= "7":
            end += 1
        return chr(int(source[index:end], 8) & 0xFF), end
    if esc in {"x", "u", "U"}:
        max_digits = 2 if esc == "x" else (4 if esc == "u" else 8)
        start = index + 1
        end = start
        while end < length and end - start < max_digits and source[end] in "0123456789abcdefABCDEF":
            end += 1
        if end > start:
            codepoint = int(source[start:end], 16)
            if codepoint <= 0x10FFFF:
                return chr(codepoint), end
        return f"\\{esc}", index + 1
    if esc == "c" and index + 1 < length:
        ctrl = source[index + 1]
        if ctrl == "\\" and index + 2 < length and source[index + 2] == "\\":
            return chr(ord("\\") & 0x1F), index + 3
        if ctrl == "?":
            return "\x7f", index + 2
        return chr(ord(ctrl) & 0x1F), index + 2
    return f"\\{esc}", index + 1


def _read_heredoc_operator(
    source: str,
    index: int,
    line_no: int,
    line_start: int,
) -> tuple[str, bool, int, int, int] | None:
    length = len(source)
    cursor, cur_line, cur_line_start = _skip_line_continuations(
        source, index + 1, line_no, line_start
    )
    if cursor >= length or source[cursor] != "<":
        return None
    cursor, cur_line, cur_line_start = _skip_line_continuations(
        source, cursor + 1, cur_line, cur_line_start
    )
    if cursor < length and source[cursor] == "<":
        return ("herestring", False, cursor + 1, cur_line, cur_line_start)
    strip_tabs = False
    if cursor < length and source[cursor] == "-":
        strip_tabs = True
        cursor += 1
    return ("heredoc", strip_tabs, cursor, cur_line, cur_line_start)


def _read_dquoted_delimiter_part(
    source: str,
    index: int,
    line_no: int,
    line_start: int,
    chars: list[str],
) -> tuple[int, int, int]:
    length = len(source)
    while index < length and source[index] != '"':
        if source[index] == "\\" and index + 1 < length:
            nxt = source[index + 1]
            if nxt in {'"', "\\", "$", "`"}:
                chars.append(nxt)
                index += 2
                continue
            if nxt == "\n":
                index += 2
                line_no += 1
                line_start = index
                continue
        if source[index] == "\n":
            line_no += 1
            line_start = index + 1
        chars.append(source[index])
        index += 1
    if index < length:
        index += 1
    return index, line_no, line_start


def _read_heredoc_delimiter(
    source: str,
    index: int,
    line_no: int,
    line_start: int,
) -> tuple[str | None, bool, int, int, int]:
    length = len(source)
    while index < length:
        if source[index] in {" ", "\t"}:
            index += 1
            continue
        if source[index] == "\\" and index + 1 < length and source[index + 1] == "\n":
            index += 2
            line_no += 1
            line_start = index
            continue
        break

    chars: list[str] = []
    quoted_seen = False
    while index < length:
        ch = source[index]
        if ch in SHELL_METACHARS or (ch == "#" and not chars and not quoted_seen):
            break
        if ch == "'":
            quoted_seen = True
            index += 1
            while index < length and source[index] != "'":
                if source[index] == "\n":
                    line_no += 1
                    line_start = index + 1
                chars.append(source[index])
                index += 1
            if index < length:
                index += 1
            continue
        if ch == "$" and index + 1 < length and source[index + 1] == "'":
            quoted_seen = True
            index += 2
            while index < length and source[index] != "'":
                if source[index] == "\\" and index + 1 < length:
                    decoded, next_index = _decode_ansi_c_escape(source, index + 1)
                    if source[index + 1] == "\n":
                        line_no += 1
                        line_start = index + 2
                    chars.append(decoded)
                    index = next_index
                    continue
                if source[index] == "\n":
                    line_no += 1
                    line_start = index + 1
                chars.append(source[index])
                index += 1
            if index < length:
                index += 1
            continue
        if ch == "$" and index + 1 < length and source[index + 1] == '"':
            quoted_seen = True
            index, line_no, line_start = _read_dquoted_delimiter_part(
                source, index + 2, line_no, line_start, chars
            )
            continue
        if ch == '"':
            quoted_seen = True
            index, line_no, line_start = _read_dquoted_delimiter_part(
                source, index + 1, line_no, line_start, chars
            )
            continue
        if ch == "\\" and index + 1 < length:
            if source[index + 1] == "\n":
                index += 2
                line_no += 1
                line_start = index
                continue
            quoted_seen = True
            chars.append(source[index + 1])
            index += 2
            continue
        chars.append(ch)
        index += 1
    if not chars and not quoted_seen:
        return None, False, index, line_no, line_start
    return "".join(chars), quoted_seen, index, line_no, line_start


def _is_arith_double_paren(source: str, open_index: int) -> bool:
    length = len(source)
    index = open_index + 2
    depth = 1
    brace_depth = 0
    quote: str | None = None
    at_word_start = True

    while index < length:
        ch = source[index]
        if quote == "'":
            if ch == "'":
                quote = None
            index += 1
            continue
        if quote == "$'":
            if ch == "\\" and index + 1 < length:
                index += 2
                continue
            if ch == "'":
                quote = None
            index += 1
            continue
        if quote == '"':
            if ch == "\\" and index + 1 < length:
                index += 2
                continue
            if ch == '"':
                quote = None
            index += 1
            continue
        if brace_depth > 0:
            if ch == "\\" and index + 1 < length:
                index += 2
                continue
            if ch == "{":
                brace_depth += 1
            elif ch == "}":
                brace_depth -= 1
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            if source[index + 1] != "\n":
                at_word_start = False
            index += 2
            continue
        if ch in {" ", "\t", "\r", "\n"}:
            at_word_start = True
            index += 1
            continue
        if ch == "#" and at_word_start:
            return False
        if ch == "'":
            quote = "'"
            at_word_start = False
            index += 1
            continue
        if ch == '"':
            quote = '"'
            at_word_start = False
            index += 1
            continue
        if ch == "$" and index + 1 < length:
            nxt = source[index + 1]
            at_word_start = False
            if nxt == "'":
                quote = "$'"
                index += 2
                continue
            if nxt == "{":
                brace_depth = 1
                index += 2
                continue
            index += 1
            continue
        if ch == "(":
            depth += 1
            at_word_start = True
            index += 1
            continue
        if ch == ")":
            depth -= 1
            if depth == 0:
                return index + 1 < length and source[index + 1] == ")"
            at_word_start = True
            index += 1
            continue
        at_word_start = ch in {"|", "&", ";", "<", ">"}
        index += 1
    return False


def _count_trailing_backslashes(text: str) -> int:
    count = 0
    pos = len(text) - 1
    while pos >= 0 and text[pos] == "\\":
        count += 1
        pos -= 1
    return count


def _read_heredoc_logical_line(
    source: str,
    index: int,
    line_no: int,
    *,
    quoted: bool,
    in_backtick: bool,
) -> tuple[str, int, int]:
    length = len(source)
    parts: list[str] = []
    while index < length:
        nl = source.find("\n", index)
        if nl == -1:
            parts.append(source[index:])
            return "".join(parts), length, line_no
        raw_line = source[index:nl]
        index = nl + 1
        line_no += 1
        if quoted and not in_backtick:
            return raw_line, index, line_no
        trailing_bs = _count_trailing_backslashes(raw_line)
        if in_backtick:
            if trailing_bs % 2 == 1:
                kept = (trailing_bs - 1) // 2
                parts.append(raw_line[:-trailing_bs])
                if kept > 0:
                    parts.append("\\" * kept)
                continue
            if trailing_bs > 0:
                parts.append(raw_line[:-trailing_bs])
                parts.append("\\" * (trailing_bs // 2))
            else:
                parts.append(raw_line)
            if not quoted:
                joined = "".join(parts)
                if _count_trailing_backslashes(joined) % 2 == 1:
                    parts = [joined[:-1]]
                    continue
                return joined, index, line_no
            return "".join(parts), index, line_no
        if trailing_bs % 2 == 1:
            parts.append(raw_line[:-1])
            continue
        parts.append(raw_line)
        return "".join(parts), index, line_no
    return "".join(parts), index, line_no


def _is_heredoc_arith_double_paren(
    line: str,
    open_index: int,
    source: str,
    next_source_index: int,
) -> bool:
    if "))" in line[open_index + 2 :]:
        return _is_arith_double_paren(line, open_index)
    combined = f"{line}\n{source[next_source_index:]}"
    return _is_arith_double_paren(combined, open_index)


def _advance_heredoc_expansions(
    line: str,
    stack: list[_ShellFrame],
    inner_heredocs: list[_PendingHeredoc],
    source: str,
    next_source_index: int,
) -> None:
    length = len(line)
    pos = 0
    while pos < length:
        ch = line[pos]
        if not stack:
            if ch == "\\" and pos + 1 < length:
                pos += 2
                continue
            if ch == "$" and pos + 1 < length:
                nxt = line[pos + 1]
                if (
                    nxt == "("
                    and pos + 2 < length
                    and line[pos + 2] == "("
                    and _is_heredoc_arith_double_paren(line, pos + 1, source, next_source_index)
                ):
                    stack.append(_ShellFrame(mode="arith", paren_depth=2))
                    pos += 3
                    continue
                if nxt == "(":
                    stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                    pos += 2
                    continue
                if nxt == "{":
                    stack.append(_ShellFrame(mode="param", in_dquote=True))
                    pos += 2
                    continue
            if ch == "`":
                stack.append(_ShellFrame(mode="backtick"))
                pos += 1
                continue
            pos += 1
            continue

        frame = stack[-1]
        if frame.mode == "squote":
            if ch == "'":
                stack.pop()
            pos += 1
            continue

        if frame.mode == "ansi_squote":
            if ch == "\\" and pos + 1 < length:
                pos += 2
                continue
            if ch == "'":
                stack.pop()
            pos += 1
            continue

        if frame.mode == "dquote":
            if ch == "\\" and pos + 1 < length:
                pos += 2
                continue
            if ch == '"':
                stack.pop()
                pos += 1
                continue
            if ch == "$" and pos + 1 < length:
                nxt = line[pos + 1]
                if (
                    nxt == "("
                    and pos + 2 < length
                    and line[pos + 2] == "("
                    and _is_heredoc_arith_double_paren(line, pos + 1, source, next_source_index)
                ):
                    stack.append(_ShellFrame(mode="arith", paren_depth=2))
                    pos += 3
                    continue
                if nxt == "(":
                    stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                    pos += 2
                    continue
                if nxt == "{":
                    stack.append(_ShellFrame(mode="param", in_dquote=True))
                    pos += 2
                    continue
            if ch == "`":
                stack.append(_ShellFrame(mode="backtick"))
                pos += 1
                continue
            pos += 1
            continue

        if frame.mode == "param":
            if ch == "\\" and pos + 1 < length:
                pos += 2
                continue
            if ch == "}":
                stack.pop()
                pos += 1
                continue
            if ch == '"':
                stack.append(_ShellFrame(mode="dquote"))
                pos += 1
                continue
            if ch == "'" and not frame.in_dquote:
                stack.append(_ShellFrame(mode="squote"))
                pos += 1
                continue
            if ch == "$" and pos + 1 < length:
                nxt = line[pos + 1]
                if nxt == "'" and not frame.in_dquote:
                    stack.append(_ShellFrame(mode="ansi_squote"))
                    pos += 2
                    continue
                if (
                    nxt == "("
                    and pos + 2 < length
                    and line[pos + 2] == "("
                    and _is_heredoc_arith_double_paren(line, pos + 1, source, next_source_index)
                ):
                    stack.append(_ShellFrame(mode="arith", paren_depth=2))
                    pos += 3
                    continue
                if nxt == "(":
                    stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                    pos += 2
                    continue
                if nxt == "{":
                    stack.append(_ShellFrame(mode="param", in_dquote=frame.in_dquote))
                    pos += 2
                    continue
            if ch == "`":
                stack.append(_ShellFrame(mode="backtick"))
                pos += 1
                continue
            pos += 1
            continue

        if frame.mode == "arith":
            if ch == "\\" and pos + 1 < length:
                pos += 2
                continue
            if ch == "(":
                frame.paren_depth += 1
            elif ch == ")":
                frame.paren_depth -= 1
                if frame.paren_depth <= 0:
                    stack.pop()
            pos += 1
            continue

        if ch == "\\" and pos + 1 < length:
            frame.at_word_start = False
            pos += 2
            continue
        if ch in {" ", "\t", "\r"}:
            if frame.in_regex_rhs:
                if frame.regex_paren_depth > 0:
                    frame.at_word_start = False
                else:
                    frame.in_regex_rhs = False
                    frame.at_word_start = True
            else:
                frame.at_word_start = True
            pos += 1
            continue
        if ch == "#" and frame.at_word_start:
            break
        if frame.expect_regex_rhs:
            frame.expect_regex_rhs = False
            frame.in_regex_rhs = True
        if ch == "'":
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="squote"))
            pos += 1
            continue
        if ch == '"':
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="dquote"))
            pos += 1
            continue
        if ch == "$" and pos + 1 < length:
            nxt = line[pos + 1]
            frame.at_word_start = False
            if nxt == "'":
                stack.append(_ShellFrame(mode="ansi_squote"))
                pos += 2
                continue
            if (
                nxt == "("
                and pos + 2 < length
                and line[pos + 2] == "("
                and _is_heredoc_arith_double_paren(line, pos + 1, source, next_source_index)
            ):
                stack.append(_ShellFrame(mode="arith", paren_depth=2))
                pos += 3
                continue
            if nxt == "(":
                stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                pos += 2
                continue
            if nxt == "{":
                stack.append(_ShellFrame(mode="param", in_dquote=False))
                pos += 2
                continue
            pos += 1
            continue
        if ch == "`":
            if frame.mode == "backtick":
                stack.pop()
            else:
                frame.at_word_start = False
                stack.append(_ShellFrame(mode="backtick"))
            pos += 1
            continue
        if ch == "<" and not frame.in_regex_rhs:
            op = _read_heredoc_operator(line, pos, 1, 0)
            if op is not None:
                kind_op, strip_tabs, cursor, _, _ = op
                if kind_op == "herestring":
                    frame.at_word_start = True
                    pos = cursor
                    continue
                delimiter, quoted_seen, next_pos, _, _ = _read_heredoc_delimiter(line, cursor, 1, 0)
                if delimiter is not None:
                    inner_heredocs.append(
                        _PendingHeredoc(
                            delimiter=delimiter,
                            strip_tabs=strip_tabs,
                            quoted=quoted_seen,
                            in_backtick=frame.mode == "backtick",
                        )
                    )
                    frame.at_word_start = False
                    pos = next_pos
                    continue
                frame.at_word_start = True
                pos = cursor
                continue
        if (
            frame.at_word_start
            and not frame.in_double_bracket
            and ch == "["
            and pos + 1 < length
            and line[pos + 1] == "["
            and (pos + 2 == length or line[pos + 2] in SHELL_METACHARS)
        ):
            frame.in_double_bracket = True
            frame.at_word_start = False
            pos += 2
            continue
        if (
            frame.at_word_start
            and frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "]"
            and pos + 1 < length
            and line[pos + 1] == "]"
            and (pos + 2 == length or line[pos + 2] in SHELL_METACHARS)
        ):
            frame.in_double_bracket = False
            frame.expect_regex_rhs = False
            frame.in_regex_rhs = False
            frame.regex_paren_depth = 0
            frame.at_word_start = False
            pos += 2
            continue
        if (
            frame.at_word_start
            and frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "="
            and pos + 1 < length
            and line[pos + 1] == "~"
            and (pos + 2 == length or line[pos + 2] in SHELL_METACHARS)
        ):
            frame.expect_regex_rhs = True
            frame.at_word_start = False
            pos += 2
            continue
        if (
            frame.at_word_start
            and not frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "("
            and pos + 1 < length
            and line[pos + 1] == "("
            and _is_heredoc_arith_double_paren(line, pos, source, next_source_index)
        ):
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="arith", paren_depth=2))
            pos += 2
            continue
        if ch == "(":
            if frame.in_regex_rhs:
                frame.regex_paren_depth += 1
                frame.at_word_start = False
            else:
                if frame.mode == "cmd_subst":
                    frame.paren_depth += 1
                frame.at_word_start = True
            pos += 1
            continue
        if ch == ")":
            if frame.in_regex_rhs:
                if frame.regex_paren_depth > 0:
                    frame.regex_paren_depth -= 1
                    frame.at_word_start = False
                    pos += 1
                    continue
                frame.in_regex_rhs = False
            if frame.mode == "cmd_subst":
                frame.paren_depth -= 1
                if frame.paren_depth <= 0:
                    stack.pop()
                    pos += 1
                    continue
            frame.at_word_start = True
            pos += 1
            continue
        frame.at_word_start = ch in SHELL_METACHARS
        pos += 1

    if stack and stack[-1].mode in {"cmd_subst", "backtick"}:
        top = stack[-1]
        top.at_word_start = True
        top.expect_regex_rhs = False
        top.in_regex_rhs = False
        top.regex_paren_depth = 0


def _consume_heredocs(
    source: str,
    index: int,
    line_no: int,
    pending: list[_PendingHeredoc],
) -> tuple[int, int]:
    length = len(source)
    for spec in pending:
        exp_stack: list[_ShellFrame] = []
        inner_heredocs: list[_PendingHeredoc] = []
        while index < length:
            logical_line, index, line_no = _read_heredoc_logical_line(
                source,
                index,
                line_no,
                quoted=spec.quoted,
                in_backtick=spec.in_backtick,
            )
            if not exp_stack:
                candidate = logical_line.rstrip("\r")
                if spec.strip_tabs:
                    candidate = candidate.lstrip("\t")
                if candidate == spec.delimiter:
                    break
            if not spec.quoted:
                _advance_heredoc_expansions(logical_line, exp_stack, inner_heredocs, source, index)
                if inner_heredocs:
                    index, line_no = _consume_heredocs(source, index, line_no, inner_heredocs)
    pending.clear()
    return index, line_no


def scan_shell_source(rel_path: str, source: str) -> list[RawComment]:
    """Scan a POSIX/bash/zsh script using a quote- and heredoc-aware state machine."""
    comments: list[RawComment] = []
    stack: list[_ShellFrame] = [_ShellFrame(mode="top")]
    pending_heredocs: list[_PendingHeredoc] = []
    length = len(source)
    index = 0
    line_no = 1
    line_start = 0

    while index < length:
        frame = stack[-1]
        ch = source[index]

        if frame.mode == "squote":
            if ch == "'":
                stack.pop()
            elif ch == "\n":
                line_no += 1
                line_start = index + 1
            index += 1
            continue

        if frame.mode == "ansi_squote":
            if ch == "\\" and index + 1 < length:
                if source[index + 1] == "\n":
                    line_no += 1
                    line_start = index + 2
                index += 2
                continue
            if ch == "'":
                stack.pop()
            elif ch == "\n":
                line_no += 1
                line_start = index + 1
            index += 1
            continue

        if frame.mode == "dquote":
            if ch == "\\" and index + 1 < length:
                if source[index + 1] == "\n":
                    line_no += 1
                    line_start = index + 2
                index += 2
                continue
            if ch == '"':
                stack.pop()
                index += 1
                continue
            if ch == "$" and index + 1 < length:
                nxt = source[index + 1]
                if (
                    nxt == "("
                    and index + 2 < length
                    and source[index + 2] == "("
                    and _is_arith_double_paren(source, index + 1)
                ):
                    stack.append(_ShellFrame(mode="arith", paren_depth=2))
                    index += 3
                    continue
                if nxt == "(":
                    stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                    index += 2
                    continue
                if nxt == "{":
                    stack.append(_ShellFrame(mode="param", in_dquote=True))
                    index += 2
                    continue
            if ch == "`":
                stack.append(_ShellFrame(mode="backtick"))
                index += 1
                continue
            if ch == "\n":
                line_no += 1
                line_start = index + 1
            index += 1
            continue

        if frame.mode == "param":
            if ch == "\\" and index + 1 < length:
                if source[index + 1] == "\n":
                    line_no += 1
                    line_start = index + 2
                index += 2
                continue
            if ch == "}":
                stack.pop()
                index += 1
                continue
            if ch == '"':
                stack.append(_ShellFrame(mode="dquote"))
                index += 1
                continue
            if ch == "'" and not frame.in_dquote:
                stack.append(_ShellFrame(mode="squote"))
                index += 1
                continue
            if ch == "$" and index + 1 < length:
                nxt = source[index + 1]
                if nxt == "'" and not frame.in_dquote:
                    stack.append(_ShellFrame(mode="ansi_squote"))
                    index += 2
                    continue
                if (
                    nxt == "("
                    and index + 2 < length
                    and source[index + 2] == "("
                    and _is_arith_double_paren(source, index + 1)
                ):
                    stack.append(_ShellFrame(mode="arith", paren_depth=2))
                    index += 3
                    continue
                if nxt == "(":
                    stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                    index += 2
                    continue
                if nxt == "{":
                    stack.append(_ShellFrame(mode="param", in_dquote=frame.in_dquote))
                    index += 2
                    continue
            if ch == "`":
                stack.append(_ShellFrame(mode="backtick"))
                index += 1
                continue
            if ch == "\n":
                line_no += 1
                line_start = index + 1
            index += 1
            continue

        if frame.mode == "arith":
            if ch == "\\" and index + 1 < length:
                if source[index + 1] == "\n":
                    line_no += 1
                    line_start = index + 2
                index += 2
                continue
            if ch == "(":
                frame.paren_depth += 1
            elif ch == ")":
                frame.paren_depth -= 1
                if frame.paren_depth <= 0:
                    stack.pop()
            elif ch == "\n":
                line_no += 1
                line_start = index + 1
            index += 1
            continue

        if ch == "\\" and index + 1 < length:
            if source[index + 1] == "\n":
                line_no += 1
                line_start = index + 2
            else:
                frame.at_word_start = False
            index += 2
            continue

        if ch == "\n":
            index += 1
            line_no += 1
            frame.at_word_start = True
            frame.expect_regex_rhs = False
            frame.in_regex_rhs = False
            frame.regex_paren_depth = 0
            if pending_heredocs:
                index, line_no = _consume_heredocs(source, index, line_no, pending_heredocs)
            line_start = index
            continue

        if ch in {" ", "\t", "\r"}:
            if frame.in_regex_rhs:
                if frame.regex_paren_depth > 0:
                    frame.at_word_start = False
                else:
                    frame.in_regex_rhs = False
                    frame.at_word_start = True
            else:
                frame.at_word_start = True
            index += 1
            continue

        if ch == "#" and frame.at_word_start:
            end = source.find("\n", index)
            if end == -1:
                end = length
            text = source[index:end].rstrip("\r")
            kind = "full-line" if source[line_start:index].strip() == "" else "trailing"
            comments.append(
                RawComment(
                    path=rel_path,
                    line=line_no,
                    end_line=line_no,
                    language="shell",
                    family="shell",
                    kind=kind,
                    text=text,
                    start=index,
                    end=index + len(text),
                    style="hash",
                )
            )
            index = end
            frame.at_word_start = True
            continue

        if frame.expect_regex_rhs:
            frame.expect_regex_rhs = False
            frame.in_regex_rhs = True

        if ch == "'":
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="squote"))
            index += 1
            continue

        if ch == '"':
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="dquote"))
            index += 1
            continue

        if ch == "$" and index + 1 < length:
            nxt = source[index + 1]
            frame.at_word_start = False
            if nxt == "'":
                stack.append(_ShellFrame(mode="ansi_squote"))
                index += 2
                continue
            if (
                nxt == "("
                and index + 2 < length
                and source[index + 2] == "("
                and _is_arith_double_paren(source, index + 1)
            ):
                stack.append(_ShellFrame(mode="arith", paren_depth=2))
                index += 3
                continue
            if nxt == "(":
                stack.append(_ShellFrame(mode="cmd_subst", paren_depth=1))
                index += 2
                continue
            if nxt == "{":
                stack.append(_ShellFrame(mode="param", in_dquote=False))
                index += 2
                continue
            index += 1
            continue

        if ch == "`":
            if frame.mode == "backtick":
                stack.pop()
            else:
                frame.at_word_start = False
                stack.append(_ShellFrame(mode="backtick"))
            index += 1
            continue

        if ch == "<" and not frame.in_regex_rhs:
            op = _read_heredoc_operator(source, index, line_no, line_start)
            if op is not None:
                kind_op, strip_tabs, cursor, cur_line, cur_line_start = op
                line_no = cur_line
                line_start = cur_line_start
                if kind_op == "herestring":
                    frame.at_word_start = True
                    index = cursor
                    continue
                delimiter, quoted_seen, next_index, line_no, line_start = _read_heredoc_delimiter(
                    source, cursor, line_no, line_start
                )
                if delimiter is not None:
                    pending_heredocs.append(
                        _PendingHeredoc(
                            delimiter=delimiter,
                            strip_tabs=strip_tabs,
                            quoted=quoted_seen,
                            in_backtick=frame.mode == "backtick",
                        )
                    )
                    frame.at_word_start = False
                    index = next_index
                    continue
                frame.at_word_start = True
                index = cursor
                continue

        if (
            frame.at_word_start
            and not frame.in_double_bracket
            and ch == "["
            and index + 1 < length
            and source[index + 1] == "["
            and (index + 2 == length or source[index + 2] in SHELL_METACHARS)
        ):
            frame.in_double_bracket = True
            frame.at_word_start = False
            index += 2
            continue

        if (
            frame.at_word_start
            and frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "]"
            and index + 1 < length
            and source[index + 1] == "]"
            and (index + 2 == length or source[index + 2] in SHELL_METACHARS)
        ):
            frame.in_double_bracket = False
            frame.expect_regex_rhs = False
            frame.in_regex_rhs = False
            frame.regex_paren_depth = 0
            frame.at_word_start = False
            index += 2
            continue

        if (
            frame.at_word_start
            and frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "="
            and index + 1 < length
            and source[index + 1] == "~"
            and (index + 2 == length or source[index + 2] in SHELL_METACHARS)
        ):
            frame.expect_regex_rhs = True
            frame.at_word_start = False
            index += 2
            continue

        if (
            frame.at_word_start
            and not frame.in_double_bracket
            and not frame.in_regex_rhs
            and ch == "("
            and index + 1 < length
            and source[index + 1] == "("
            and _is_arith_double_paren(source, index)
        ):
            frame.at_word_start = False
            stack.append(_ShellFrame(mode="arith", paren_depth=2))
            index += 2
            continue

        if ch == "(":
            if frame.in_regex_rhs:
                frame.regex_paren_depth += 1
                frame.at_word_start = False
                index += 1
                continue
            if frame.mode == "cmd_subst":
                frame.paren_depth += 1
            frame.at_word_start = True
            index += 1
            continue

        if ch == ")":
            if frame.in_regex_rhs:
                if frame.regex_paren_depth > 0:
                    frame.regex_paren_depth -= 1
                    frame.at_word_start = False
                    index += 1
                    continue
                frame.in_regex_rhs = False
            if frame.mode == "cmd_subst":
                frame.paren_depth -= 1
                if frame.paren_depth <= 0:
                    stack.pop()
                    index += 1
                    continue
            frame.at_word_start = True
            index += 1
            continue

        if ch in {"|", "&", ";", "<", ">"}:
            if frame.in_regex_rhs and frame.regex_paren_depth > 0:
                frame.at_word_start = False
            else:
                frame.in_regex_rhs = False
                frame.at_word_start = True
            index += 1
            continue

        frame.at_word_start = False
        index += 1

    return _mark_header_comments(source, comments)


def count_sql_comments(source: str) -> tuple[int, int]:
    """Return (comment_count, comment_line_count) for SQL source."""
    count = 0
    lines = 0
    length = len(source)
    index = 0
    while index < length:
        ch = source[index]
        if ch in {"'", '"', "`"}:
            quote = ch
            index += 1
            while index < length:
                if source[index] == quote:
                    if index + 1 < length and source[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if ch == "-" and index + 1 < length and source[index + 1] == "-":
            end = source.find("\n", index + 2)
            index = length if end == -1 else end + 1
            count += 1
            lines += 1
            continue
        if ch == "/" and index + 1 < length and source[index + 1] == "*":
            end = source.find("*/", index + 2)
            comment_slice = source[index:] if end == -1 else source[index : end + 2]
            index = length if end == -1 else end + 2
            count += 1
            lines += comment_slice.count("\n") + 1
            continue
        index += 1
    return count, lines


def scan_ts_js_files(
    root: Path,
    rel_paths: list[str],
    typescript_path: Path = DEFAULT_TYPESCRIPT_PATH,
) -> dict[str, JsFileScan]:
    """Invoke the TypeScript scanner Node helper across all TS/JS files in one call."""
    if not rel_paths:
        return {}
    if not typescript_path.is_file():
        raise RuntimeError(
            f"TypeScript compiler not found at {typescript_path}. "
            "Run 'npm --prefix apps/web ci --ignore-scripts --no-audit --no-fund'."
        )
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node executable is required to scan TypeScript/JavaScript files")

    payload = {
        "files": [
            {"rel_path": rel_path, "abs_path": str((root / rel_path).resolve())}
            for rel_path in rel_paths
        ]
    }
    env = {**os.environ, "TRADING_MAX_TYPESCRIPT_PATH": str(typescript_path)}
    completed = subprocess.run(  # noqa: S603
        [node, str(TS_SCANNER_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown error"
        raise RuntimeError(f"TypeScript comment scanner failed: {detail}")

    raw_by_file: dict[str, dict[str, object]] = json.loads(completed.stdout)
    parsed: dict[str, JsFileScan] = {}
    for rel_path in rel_paths:
        file_payload = raw_by_file.get(rel_path)
        if not file_payload:
            parsed[rel_path] = JsFileScan(comments=[], jsx_wrappers=(), clean_lines=frozenset())
            continue
        raw_entries = file_payload.get("comments", [])
        raw_wrappers = file_payload.get("jsx_wrappers", [])
        raw_clean_lines = file_payload.get("clean_lines", [])
        language = LANGUAGE_BY_EXTENSION[Path(rel_path).suffix.lower()]
        file_comments: list[RawComment] = []
        for entry in raw_entries:
            wrapper_id = entry["jsx_wrapper_id"]
            file_comments.append(
                RawComment(
                    path=rel_path,
                    line=int(entry["line"]),
                    end_line=int(entry["end_line"]),
                    language=language,
                    family="js",
                    kind=str(entry["kind"]),
                    text=str(entry["text"]),
                    start=0,
                    end=0,
                    style=str(entry["style"]),
                    is_header=bool(entry["is_header"]),
                    at_file_start=bool(entry["at_file_start"]),
                    jsx_wrapper_id=int(wrapper_id) if wrapper_id is not None else None,
                )
            )
        wrappers = tuple((int(w["start_line"]), int(w["end_line"])) for w in raw_wrappers)
        clean_lines = frozenset(int(line_no) for line_no in raw_clean_lines)
        parsed[rel_path] = JsFileScan(
            comments=file_comments,
            jsx_wrappers=wrappers,
            clean_lines=clean_lines,
        )
    return parsed


def compute_js_removable_lines(
    js_scan: JsFileScan,
    counted_indices: set[int],
) -> int:
    """Count JS/TS lines cleared using Node-computed line metadata."""
    if not counted_indices or not js_scan.clean_lines:
        return 0
    jsx_groups: dict[int, list[int]] = defaultdict(list)
    for idx, comment in enumerate(js_scan.comments):
        if comment.jsx_wrapper_id is not None:
            jsx_groups[comment.jsx_wrapper_id].append(idx)

    deleted_wrappers = {
        wrapper_id
        for wrapper_id, indices in jsx_groups.items()
        if all(idx in counted_indices for idx in indices)
    }

    touched_lines: set[int] = set()
    for wrapper_id in deleted_wrappers:
        start_line, end_line = js_scan.jsx_wrappers[wrapper_id]
        touched_lines.update(range(start_line, end_line + 1))
    for idx in counted_indices:
        comment = js_scan.comments[idx]
        touched_lines.update(range(comment.line, comment.end_line + 1))

    blocked_lines: set[int] = set()
    for idx, comment in enumerate(js_scan.comments):
        if idx not in counted_indices:
            blocked_lines.update(range(comment.line, comment.end_line + 1))
    for wrapper_id in jsx_groups:
        if wrapper_id not in deleted_wrappers:
            start_line, end_line = js_scan.jsx_wrappers[wrapper_id]
            blocked_lines.add(start_line)
            blocked_lines.add(end_line)

    return len((touched_lines & js_scan.clean_lines) - blocked_lines)


def compute_removable_lines(
    source: str,
    raw_comments: list[RawComment],
    counted_indices: set[int],
) -> int:
    """Count lines that become whitespace-only once all counted comments are deleted."""
    if not counted_indices:
        return 0
    spans = [(raw_comments[idx].start, raw_comments[idx].end) for idx in counted_indices]
    chars = list(source)
    touched_positions = False
    for start, end in spans:
        clamped_start = max(0, start)
        clamped_end = min(len(chars), end)
        for pos in range(clamped_start, clamped_end):
            if chars[pos] != "\n":
                chars[pos] = " "
            touched_positions = True

    if not touched_positions:
        return 0

    offsets = _line_offsets(source)
    touched_lines: set[int] = set()
    for start, end in spans:
        start_line = source.count("\n", 0, max(0, start))
        end_line = source.count("\n", 0, max(start, end - 1))
        touched_lines.update(range(start_line, end_line + 1))

    stripped_source = "".join(chars)
    removable = 0
    for line_idx in touched_lines:
        if line_idx >= len(offsets) - 1:
            continue
        line_text = stripped_source[offsets[line_idx] : offsets[line_idx + 1]]
        if line_text.strip() == "":
            removable += 1
    return removable


def _should_prune_dir(rel_dir: Path, name: str) -> bool:
    if name in SKIP_DEPENDENCY_AND_CACHE_DIRS:
        return True
    child_prefix = f"{name}/" if rel_dir == Path() else f"{rel_dir.as_posix()}/{name}/"
    return child_prefix.startswith(SKIP_PREFIXES)


def discover_files(root: Path) -> list[str]:
    """Return sorted repository-relative paths excluding ignored and skipped files."""
    git = shutil.which("git")
    use_git = git is not None and (root / ".git").exists()
    candidates: list[str] = []
    if use_git and git is not None:
        completed = subprocess.run(  # noqa: S603
            [git, "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=True,
        )
        candidates = [p for p in completed.stdout.decode("utf-8").split("\0") if p]
    else:
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = Path(dirpath).relative_to(root)
            dirnames[:] = sorted(name for name in dirnames if not _should_prune_dir(rel_dir, name))
            for filename in sorted(filenames):
                rel = filename if rel_dir == Path() else f"{rel_dir.as_posix()}/{filename}"
                candidates.append(rel)

    selected: list[str] = []
    for rel_path in sorted(set(candidates)):
        if should_skip_path(rel_path):
            continue
        full_path = root / rel_path
        if full_path.is_symlink() or not full_path.is_file():
            continue
        selected.append(rel_path)
    return selected


def scan_repository(
    root: Path,
    typescript_path: Path = DEFAULT_TYPESCRIPT_PATH,
) -> ScanSummary:
    """Scan all eligible files under *root* and return structured comment metrics."""
    paths = discover_files(root)
    python_paths: list[str] = []
    shell_paths: list[str] = []
    ts_js_paths: list[str] = []
    sql_paths: list[str] = []
    for rel_path in paths:
        suffix = Path(rel_path).suffix.lower()
        if suffix in PYTHON_EXTENSIONS:
            python_paths.append(rel_path)
        elif suffix in SHELL_EXTENSIONS or (suffix == "" and has_shell_shebang(root / rel_path)):
            shell_paths.append(rel_path)
        elif suffix in TS_JS_EXTENSIONS:
            ts_js_paths.append(rel_path)
        elif suffix in SQL_EXTENSIONS:
            sql_paths.append(rel_path)

    raw_by_file: dict[str, list[RawComment]] = {}
    source_by_file: dict[str, str] = {}
    js_scans_by_file: dict[str, JsFileScan] = {}
    python_docstrings = 0
    python_docstring_lines = 0
    python_docstrings_by_file: dict[str, int] = {}

    for rel_path in python_paths:
        raw_bytes = (root / rel_path).read_bytes()
        raw_comments, decoded, doc_count, doc_lines = scan_python_source(rel_path, raw_bytes)
        raw_by_file[rel_path] = raw_comments
        if raw_comments:
            source_by_file[rel_path] = decoded
        if doc_count:
            python_docstrings += doc_count
            python_docstring_lines += doc_lines
            python_docstrings_by_file[rel_path] = doc_count

    for rel_path in shell_paths:
        source = (root / rel_path).read_bytes().decode("utf-8")
        raw_comments = scan_shell_source(rel_path, source)
        raw_by_file[rel_path] = raw_comments
        if raw_comments:
            source_by_file[rel_path] = source

    ts_raw = scan_ts_js_files(root, ts_js_paths, typescript_path=typescript_path)
    for rel_path, js_scan in ts_raw.items():
        raw_by_file[rel_path] = js_scan.comments
        if js_scan.comments:
            js_scans_by_file[rel_path] = js_scan

    sql_comments = 0
    sql_comment_lines = 0
    sql_comments_by_file: dict[str, int] = {}
    for rel_path in sql_paths:
        source = (root / rel_path).read_text(encoding="utf-8")
        comment_count, line_count = count_sql_comments(source)
        if comment_count:
            sql_comments += comment_count
            sql_comment_lines += line_count
            sql_comments_by_file[rel_path] = comment_count

    counts_by_file: dict[str, int] = {}
    comments: list[CountedComment] = []
    removable_lines = 0
    removable_lines_by_file: dict[str, int] = {}
    excluded_by_rule: Counter[str] = Counter()
    excluded_by_file: dict[str, int] = {}

    for rel_path in sorted(raw_by_file):
        raw_comments = raw_by_file[rel_path]
        if not raw_comments:
            continue
        counted_indices: set[int] = set()
        file_excluded = 0
        for idx, raw_comment in enumerate(raw_comments):
            rule_name = match_directive(raw_comment)
            if rule_name is not None:
                excluded_by_rule[rule_name] += 1
                file_excluded += 1
                continue
            counted_indices.add(idx)
            comments.append(
                CountedComment(
                    path=raw_comment.path,
                    line=raw_comment.line,
                    end_line=raw_comment.end_line,
                    language=raw_comment.language,
                    kind=raw_comment.kind,
                    text=raw_comment.text,
                )
            )
        if file_excluded:
            excluded_by_file[rel_path] = file_excluded
        if counted_indices:
            counts_by_file[rel_path] = len(counted_indices)
            js_scan = js_scans_by_file.get(rel_path)
            if js_scan is not None:
                file_removable = compute_js_removable_lines(js_scan, counted_indices)
            else:
                file_removable = compute_removable_lines(
                    source_by_file[rel_path],
                    raw_comments,
                    counted_indices,
                )
            removable_lines += file_removable
            if file_removable:
                removable_lines_by_file[rel_path] = file_removable

    return ScanSummary(
        files_scanned=len(python_paths) + len(shell_paths) + len(ts_js_paths),
        counts_by_file=dict(sorted(counts_by_file.items())),
        comments=comments,
        removable_lines=removable_lines,
        removable_lines_by_file=dict(sorted(removable_lines_by_file.items())),
        excluded_directives_by_rule=dict(sorted(excluded_by_rule.items())),
        excluded_directives_by_file=dict(sorted(excluded_by_file.items())),
        python_docstrings=python_docstrings,
        python_docstring_lines=python_docstring_lines,
        python_docstrings_by_file=dict(sorted(python_docstrings_by_file.items())),
        sql_comments=sql_comments,
        sql_comment_lines=sql_comment_lines,
        sql_comments_by_file=dict(sorted(sql_comments_by_file.items())),
    )


def find_baseline_regressions(
    candidate: dict[str, int],
    trusted: dict[str, int],
    *,
    subject: str = "Baseline",
    base_label: str = "previous baseline",
) -> list[str]:
    """Return violations where *candidate* raises or adds any positive entry over *trusted*."""
    regressions: list[str] = []
    for path in sorted(candidate):
        count = candidate[path]
        if count <= 0:
            continue
        if path not in trusted:
            regressions.append(
                f"{subject} added new commented file (allowed 0 in {base_label}, found {count}): "
                f"{path}. Delete comments or move decisions to docs/adr/."
            )
            continue
        previous = trusted[path]
        if count > max(0, previous):
            regressions.append(
                f"{subject} increased from {previous} to {count} (vs {base_label}): {path}. "
                "Delete new comments or move decisions to docs/adr/."
            )
    return regressions


def ratchet_baseline(
    counts: dict[str, int],
    previous: dict[str, int],
) -> tuple[dict[str, int], list[str]]:
    """Compute the next baseline if and only if no entry increases or adds a non-zero file."""
    regressions = find_baseline_regressions(
        counts,
        previous,
        subject="Comment count",
        base_label="existing baseline",
    )
    if regressions:
        return dict(previous), regressions
    next_baseline = {path: count for path, count in sorted(counts.items()) if count > 0}
    return next_baseline, []


def find_baseline_violations(
    counts: dict[str, int],
    baseline: dict[str, int],
) -> list[str]:
    """Compare scanned comment counts against the ratchet baseline."""
    violations: list[str] = []
    for path in sorted(counts):
        count = counts[path]
        if count <= 0:
            continue
        if path not in baseline:
            violations.append(
                f"New commented file (found {count}, expected 0): {path}. "
                "Delete comments or move decisions to docs/adr/."
            )
            continue
        previous = baseline[path]
        if count > previous:
            violations.append(
                f"Comment count increased from {previous} to {count}: {path}. "
                "Delete new comments or move decisions to docs/adr/."
            )

    for path in sorted(baseline):
        previous = baseline[path]
        count = counts.get(path, 0)
        if previous <= 0:
            violations.append(
                f"Stale comment baseline for {path} (recorded {previous}, must be positive). "
                "Run 'uv run python tools/check_comments.py --update-baseline' to refresh."
            )
        elif count < previous:
            violations.append(
                f"Stale comment baseline for {path} (recorded {previous}, found {count}). "
                "Run 'uv run python tools/check_comments.py --update-baseline' "
                "to record decreases or deletions."
            )
    return violations


def build_report_payload(summary: ScanSummary) -> dict[str, object]:
    """Serialize scan metrics and every counted comment for JSON reporting."""
    full_line = sum(1 for item in summary.comments if item.kind == "full-line")
    trailing = sum(1 for item in summary.comments if item.kind == "trailing")
    by_language: dict[str, dict[str, int]] = {}
    for item in summary.comments:
        bucket = by_language.setdefault(
            item.language,
            {"total": 0, "full_line": 0, "trailing": 0},
        )
        bucket["total"] += 1
        if item.kind == "full-line":
            bucket["full_line"] += 1
        else:
            bucket["trailing"] += 1

    return {
        "summary": {
            "files_scanned": summary.files_scanned,
            "files_with_comments": len(summary.counts_by_file),
            "counted_comments": len(summary.comments),
            "full_line_comments": full_line,
            "trailing_comments": trailing,
            "removable_lines": summary.removable_lines,
            "excluded_directives": sum(summary.excluded_directives_by_rule.values()),
            "excluded_directives_by_rule": summary.excluded_directives_by_rule,
            "by_language": dict(sorted(by_language.items())),
            "out_of_scope": {
                "python_docstrings": summary.python_docstrings,
                "python_docstring_lines": summary.python_docstring_lines,
                "sql_comments": summary.sql_comments,
                "sql_comment_lines": summary.sql_comment_lines,
            },
        },
        "comments": [
            {
                "path": item.path,
                "line": item.line,
                "end_line": item.end_line,
                "language": item.language,
                "kind": item.kind,
                "text": item.text,
            }
            for item in summary.comments
        ],
    }


def _lexical_abspath(path: Path) -> Path:
    absolute = path if path.is_absolute() else Path.cwd() / path
    parts: list[str] = []
    for part in absolute.parts:
        if part in {"", "."}:
            continue
        if part == "..":
            if len(parts) > 1:
                parts.pop()
            continue
        parts.append(part)
    return Path(*parts)


def _ensure_no_baseline_symlinks(
    raw_root: Path,
    resolved_root: Path,
    baseline_path: Path,
) -> None:
    if baseline_path.is_symlink():
        raise RuntimeError(
            f"Comment baseline must be a regular file, not a symlink: {baseline_path}"
        )
    raw_root_abs = _lexical_abspath(raw_root)
    baseline_abs = _lexical_abspath(baseline_path)
    rel: Path | None = None
    for root_candidate in (raw_root_abs, resolved_root):
        try:
            rel = baseline_abs.relative_to(root_candidate)
            break
        except ValueError:
            continue
    if rel is not None:
        current = resolved_root
        for part in rel.parts:
            current = current / part
            if current.is_symlink():
                raise RuntimeError(f"Comment baseline path must not traverse a symlink: {current}")
        if baseline_path.resolve() != resolved_root / rel:
            raise RuntimeError(
                f"Comment baseline path must not traverse a symlink: {baseline_path}"
            )


def write_baseline(baseline_path: Path, counts: dict[str, int]) -> None:
    """Persist sorted positive per-file comment counts."""
    if baseline_path.is_symlink():
        raise RuntimeError(
            f"Comment baseline must be a regular file, not a symlink: {baseline_path}"
        )
    ordered = {path: count for path, count in sorted(counts.items()) if count > 0}
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(f"{json.dumps(ordered, indent=2)}\n", encoding="utf-8")


def parse_baseline_json(raw_text: str, source_label: str) -> dict[str, int]:
    """Parse and validate a per-file comment baseline JSON document."""
    data = json.loads(raw_text)
    if not isinstance(data, dict) or not all(
        isinstance(key, str) and isinstance(value, int) and not isinstance(value, bool)
        for key, value in data.items()
    ):
        raise RuntimeError(f"Invalid comment baseline format in {source_label}")
    return data


def load_baseline(baseline_path: Path) -> dict[str, int]:
    """Load and validate the per-file comment baseline JSON."""
    if baseline_path.is_symlink():
        raise RuntimeError(
            f"Comment baseline must be a regular file, not a symlink: {baseline_path}"
        )
    if not baseline_path.is_file():
        raise RuntimeError(
            f"Comment baseline not found at {baseline_path}. "
            "Use --init-baseline only when bootstrapping a repository with no existing baseline."
        )
    return parse_baseline_json(baseline_path.read_text(encoding="utf-8"), str(baseline_path))


def _ls_tree_entry(
    git: str, root: Path, commit_sha: str, repo_rel_path: str
) -> tuple[str, str] | None:
    tree_check = subprocess.run(  # noqa: S603
        [git, "ls-tree", "--full-tree", "-z", commit_sha, "--", repo_rel_path],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if tree_check.returncode != 0:
        detail = tree_check.stderr.decode("utf-8", errors="replace").strip() or "git ls-tree failed"
        raise RuntimeError(f"Could not inspect {repo_rel_path} at {commit_sha[:12]}: {detail}")
    if not tree_check.stdout:
        return None
    for raw_entry in tree_check.stdout.split(b"\0"):
        if not raw_entry:
            continue
        meta_bytes, sep, path_bytes = raw_entry.partition(b"\t")
        if not sep:
            raise RuntimeError(f"Unexpected git ls-tree output for {commit_sha[:12]}")
        entry_path = path_bytes.decode("utf-8", errors="surrogateescape")
        if entry_path != repo_rel_path:
            continue
        meta_parts = meta_bytes.decode("ascii", errors="replace").split(" ")
        if len(meta_parts) < 3:
            raise RuntimeError(f"Unexpected git ls-tree metadata for {commit_sha[:12]}")
        return meta_parts[0], meta_parts[1]
    return None


def load_base_baseline(
    root: Path,
    base_ref: str,
    *,
    baseline_rel_path: str = DEFAULT_BASELINE_REL_PATH,
) -> tuple[str, dict[str, int] | None]:
    """Read the baseline JSON directly from *base_ref* at the fixed repository path."""
    if not base_ref or base_ref.startswith("-") or any(ch.isspace() for ch in base_ref):
        raise RuntimeError(f"Invalid --base-ref value: {base_ref!r}")
    normalized_rel = baseline_rel_path.replace("\\", "/")
    rel_parts = normalized_rel.split("/")
    if (
        not normalized_rel
        or normalized_rel.startswith("/")
        or any(part in {"", ".", ".."} for part in rel_parts)
    ):
        raise RuntimeError(f"Invalid trusted baseline path: {baseline_rel_path!r}")
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable is required when --base-ref is used")

    resolved = subprocess.run(  # noqa: S603
        [git, "rev-parse", "--verify", "--end-of-options", f"{base_ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if resolved.returncode != 0:
        detail = resolved.stderr.strip() or resolved.stdout.strip() or base_ref
        raise RuntimeError(f"Could not resolve --base-ref {base_ref!r}: {detail}")
    base_sha = resolved.stdout.strip()

    target_entry = _ls_tree_entry(git, root, base_sha, normalized_rel)
    if target_entry is None:
        for idx in range(1, len(rel_parts)):
            prefix = "/".join(rel_parts[:idx])
            parent_entry = _ls_tree_entry(git, root, base_sha, prefix)
            if parent_entry is not None and parent_entry != ("040000", "tree"):
                mode, obj_type = parent_entry
                raise RuntimeError(
                    f"Trusted baseline parent {prefix} in {base_sha[:12]} is not a directory "
                    f"({mode} {obj_type})"
                )
        return base_sha, None

    mode, obj_type = target_entry
    if obj_type != "blob" or mode not in {"100644", "100755"}:
        raise RuntimeError(
            f"Trusted baseline {normalized_rel} in {base_sha[:12]} is not a regular file "
            f"({mode} {obj_type})"
        )

    blob_proc = subprocess.run(  # noqa: S603
        [git, "show", f"{base_sha}:{normalized_rel}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if blob_proc.returncode != 0:
        detail = blob_proc.stderr.strip() or "git show failed"
        raise RuntimeError(f"Could not read {normalized_rel} from base {base_sha[:12]}: {detail}")
    return base_sha, parse_baseline_json(blob_proc.stdout, f"{base_sha[:12]}:{normalized_rel}")


def detect_git_renames(root: Path, base_sha: str) -> dict[str, str]:
    """Return 1-to-1 Git rename pairs (old_path -> new_path) relative to *base_sha*."""
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git executable is required when --base-ref is used")
    completed = subprocess.run(  # noqa: S603
        [
            git,
            "-c",
            "diff.renames=true",
            "-c",
            "diff.renameLimit=0",
            "diff",
            "-M",
            "--diff-filter=R",
            "--name-status",
            "-z",
            base_sha,
            "--",
        ],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip() or "git diff failed"
        raise RuntimeError(f"Could not detect renames against {base_sha[:12]}: {detail}")
    if not completed.stdout:
        return {}
    raw_tokens = completed.stdout.split(b"\0")
    if raw_tokens and raw_tokens[-1] == b"":
        raw_tokens.pop()
    renames: dict[str, str] = {}
    seen_targets: set[str] = set()
    idx = 0
    while idx < len(raw_tokens):
        status = raw_tokens[idx].decode("ascii", errors="replace")
        if not status.startswith("R") or idx + 2 >= len(raw_tokens):
            raise RuntimeError(f"Unexpected git diff rename output for {base_sha[:12]}: {status!r}")
        old_path = raw_tokens[idx + 1].decode("utf-8", errors="surrogateescape")
        new_path = raw_tokens[idx + 2].decode("utf-8", errors="surrogateescape")
        if old_path in renames or new_path in seen_targets:
            raise RuntimeError(
                f"Ambiguous git rename mapping for {base_sha[:12]}: {old_path} -> {new_path}"
            )
        renames[old_path] = new_path
        seen_targets.add(new_path)
        idx += 3
    return renames


def remap_baseline_for_renames(
    trusted: dict[str, int],
    renames: dict[str, str],
) -> dict[str, int]:
    """Project trusted per-file ceilings across 1-to-1 Git rename pairs."""
    if not renames:
        return dict(trusted)
    destinations = set(renames.values())
    remapped: dict[str, int] = {}
    for path, count in trusted.items():
        if path in renames:
            remapped[renames[path]] = count
        elif path not in destinations:
            remapped[path] = count
    return remapped


def _remap_working_baseline_for_renames(
    previous: dict[str, int],
    renames: dict[str, str],
) -> dict[str, int]:
    if not renames:
        return dict(previous)
    destinations = set(renames.values())
    remapped: dict[str, int] = {}
    for path, count in previous.items():
        if path in renames:
            remapped[renames[path]] = count
        elif path not in destinations:
            remapped[path] = count
    for old_path, new_path in renames.items():
        if old_path not in previous and new_path in previous and new_path not in remapped:
            remapped[new_path] = previous[new_path]
    return remapped


def _print_violations(header: str, violations: list[str], out_of_scope_note: str) -> None:
    print(header, file=sys.stderr)
    for violation in violations:
        print(f"- {violation}", file=sys.stderr)
    print(f"({out_of_scope_note})", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for the comment ratchet check."""
    parser = argparse.ArgumentParser(description="Check or report code comments.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--update-baseline",
        action="store_true",
        help="lower or remove entries in an existing baseline file (refuses increases/additions)",
    )
    mode_group.add_argument(
        "--init-baseline",
        action="store_true",
        help="create a brand-new baseline file when none exists yet",
    )
    parser.add_argument(
        "--report",
        nargs="?",
        const="-",
        default=None,
        metavar="PATH",
        help="write every counted comment as JSON to PATH (or stdout when omitted / '-')",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help=f"path to the per-file baseline JSON (defaults to <root>/{DEFAULT_BASELINE_REL_PATH})",
    )
    parser.add_argument(
        "--base-ref",
        default=None,
        metavar="REF",
        help=(
            "also verify the baseline did not raise or add entries compared with "
            f"REF:{DEFAULT_BASELINE_REL_PATH}"
        ),
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=TOOL_ROOT,
        help="repository root directory to scan",
    )
    args = parser.parse_args(argv)

    resolved_root = args.root.resolve()
    baseline_path = (
        args.baseline if args.baseline is not None else resolved_root / DEFAULT_BASELINE_REL_PATH
    )
    summary = scan_repository(resolved_root)
    excluded_total = sum(summary.excluded_directives_by_rule.values())
    out_of_scope_note = (
        f"excluded directives: {excluded_total}; "
        f"out of scope — Python docstrings: {summary.python_docstrings} "
        f"({summary.python_docstring_lines} lines), "
        f"SQL comments: {summary.sql_comments} ({summary.sql_comment_lines} lines)"
    )

    if args.report is not None:
        report_json = f"{json.dumps(build_report_payload(summary), indent=2, ensure_ascii=False)}\n"
        if args.report == "-":
            sys.stdout.write(report_json)
        else:
            output_path = Path(args.report)
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(report_json, encoding="utf-8")
            print(f"Wrote comment report ({len(summary.comments)} comments) to {output_path}.")
        if not args.update_baseline and not args.init_baseline:
            return 0

    try:
        _ensure_no_baseline_symlinks(args.root, resolved_root, baseline_path)
    except RuntimeError as exc:
        print(f"Comment ratchet check failed: {exc}", file=sys.stderr)
        return 1

    base_note = ""
    base_baseline: dict[str, int] | None = None
    base_sha: str | None = None
    base_renames: dict[str, str] = {}
    if args.base_ref is not None:
        try:
            base_sha, raw_base_baseline = load_base_baseline(resolved_root, args.base_ref)
            if raw_base_baseline is not None:
                base_renames = detect_git_renames(resolved_root, base_sha)
                base_baseline = remap_baseline_for_renames(raw_base_baseline, base_renames)
        except RuntimeError as exc:
            print(f"Comment ratchet check failed: {exc}", file=sys.stderr)
            return 1
        if base_baseline is None:
            base_note = (
                f"; base {base_sha[:12]} has no {DEFAULT_BASELINE_REL_PATH} "
                "(first baseline added by this change; base comparison skipped)"
            )
        else:
            base_note = f"; verified against base {base_sha[:12]}:{DEFAULT_BASELINE_REL_PATH}"

    if args.init_baseline:
        if baseline_path.is_symlink() or baseline_path.exists():
            print(
                f"Refusing --init-baseline: {baseline_path} already exists. "
                "Use --update-baseline to record decreases or deletions.",
                file=sys.stderr,
            )
            return 1
        if base_baseline is not None and base_sha is not None:
            regressions = find_baseline_regressions(
                summary.counts_by_file,
                base_baseline,
                subject="Comment count",
                base_label=f"base {base_sha[:12]}:{DEFAULT_BASELINE_REL_PATH}",
            )
            if regressions:
                _print_violations(
                    "Refusing to initialize baseline with regressions:",
                    regressions,
                    out_of_scope_note,
                )
                return 1
        write_baseline(baseline_path, summary.counts_by_file)
        print(
            f"Initialized {baseline_path} "
            f"({len(summary.counts_by_file)} files, {len(summary.comments)} comments{base_note})."
        )
        return 0

    if args.update_baseline:
        try:
            previous = load_baseline(baseline_path)
        except RuntimeError as exc:
            print(f"Refusing --update-baseline: {exc}", file=sys.stderr)
            return 1
        effective_previous = (
            _remap_working_baseline_for_renames(previous, base_renames)
            if base_baseline is not None
            else previous
        )
        next_baseline, regressions = ratchet_baseline(summary.counts_by_file, effective_previous)
        if base_baseline is not None and base_sha is not None:
            regressions.extend(
                find_baseline_regressions(
                    summary.counts_by_file,
                    base_baseline,
                    subject="Comment count",
                    base_label=f"base {base_sha[:12]}:{DEFAULT_BASELINE_REL_PATH}",
                )
            )
        if regressions:
            _print_violations(
                "Refusing to update comment baseline (only decreases and removals are allowed):",
                regressions,
                out_of_scope_note,
            )
            return 1
        write_baseline(baseline_path, next_baseline)
        print(
            f"Updated {baseline_path} "
            f"({len(next_baseline)} files, {len(summary.comments)} comments{base_note})."
        )
        return 0

    try:
        baseline = load_baseline(baseline_path)
    except RuntimeError as exc:
        print(f"Comment ratchet check failed: {exc}", file=sys.stderr)
        return 1
    violations = find_baseline_violations(summary.counts_by_file, baseline)
    if base_baseline is not None and base_sha is not None:
        violations.extend(
            find_baseline_regressions(
                baseline,
                base_baseline,
                subject="Baseline",
                base_label=f"base {base_sha[:12]}:{DEFAULT_BASELINE_REL_PATH}",
            )
        )
    if violations:
        _print_violations(
            "Comment ratchet check failed:",
            violations,
            f"{out_of_scope_note}{base_note}",
        )
        return 1

    print(
        f"Comment ratchet check passed "
        f"({summary.files_scanned} files scanned, {len(summary.counts_by_file)} files in baseline, "
        f"{len(summary.comments)} counted comments; {out_of_scope_note}{base_note})."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
