from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

from tools import check_comments as cc


def _write(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


@pytest.mark.parametrize(
    ("filename", "source", "expected_rule"),
    [
        ("script.py", "#!/usr/bin/env python3\nx = 1\n", "shebang"),
        ("enc1.py", "# -*- coding: utf-8 -*-\nx = 1\n", "encoding"),
        ("enc2.py", "#!/usr/bin/env python3\n# coding=utf-8\nx = 1\n", "encoding"),
        ("noqa_bare.py", "x = 1  # noqa\n", "noqa"),
        ("noqa_code.py", "x = 1  # noqa: S603\n", "noqa"),
        ("noqa_multi.py", "x = 1  # noqa: E501, F401\n", "noqa"),
        ("noqa_space.py", "x = 1  # noqa: E501 F401\n", "noqa"),
        ("type_ignore.py", "x = 1  # type: ignore\n", "type-ignore"),
        ("type_ignore_code.py", "x = 1  # type: ignore[arg-type]\n", "type-ignore"),
        ("type_ignore_multi.py", "x = 1  # type: ignore[assignment, misc]\n", "type-ignore"),
        ("chained_py.py", "x = 1  # type: ignore[arg-type]  # noqa: E501\n", "type-ignore"),
        ("pyright_ignore.py", "x = 1  # pyright: ignore[reportMissingImports]\n", "pyright"),
        ("pyright_mode.py", "# pyright: strict\nx = 1\n", "pyright"),
        (
            "pyright_opts.py",
            "# pyright: strict, reportUnusedImport=false\nx = 1\n",
            "pyright",
        ),
        ("mypy_dir.py", "# mypy: disallow-untyped-defs\nx = 1\n", "mypy"),
        (
            "mypy_opts.py",
            '# mypy: ignore-errors, disable-error-code="arg-type,assignment"\nx = 1\n',
            "mypy",
        ),
        ("pragma.py", "if cond:  # pragma: no cover\n    pass\n", "pragma-no-cover"),
        ("fmt_off.py", "# fmt: off\nx = [1,2]\n# fmt: on\n", "fmt"),
        ("fmt_skip.py", "x = [1,2]  # fmt: skip\n", "fmt"),
        ("isort_skip.py", "import os  # isort: skip\n", "isort"),
        ("isort_file.py", "# isort: skip_file\nimport os\n", "isort"),
        ("ruff_noqa.py", "# ruff: noqa: S603, S607\nimport subprocess\n", "ruff"),
        ("ruff_fmt.py", "# ruff: format: off\nx = [1,2]\n", "ruff"),
        ("pylint_dis.py", "x = 1  # pylint: disable=invalid-name,C0103\n", "pylint"),
        ("spdx_py.py", "# SPDX-License-Identifier: Apache-2.0\nx = 1\n", "spdx-license"),
        ("spdx_expr.py", "# SPDX-License-Identifier: (Apache-2.0 OR MIT)\nx = 1\n", "spdx-license"),
        ("license_py.py", "# Copyright (c) 2026 Engram\nx = 1\n", "spdx-license"),
        ("license_py_sym.py", "# Copyright © 2026 Engram\nx = 1\n", "spdx-license"),
        ("license_py_year.py", "# Copyright 2026 Engram\nx = 1\n", "spdx-license"),
        (
            "license_py2.py",
            "# Licensed under the Apache License, Version 2.0\nx = 1\n",
            "spdx-license",
        ),
        (
            "license_header_stack.py",
            "#!/usr/bin/env python3\n"
            "# -*- coding: utf-8 -*-\n"
            "# SPDX-License-Identifier: Apache-2.0\n"
            "# Copyright (c) 2026 Engram\n"
            "x = 1\n",
            "spdx-license",
        ),
        ("run.sh", "#!/usr/bin/env bash\necho ok\n", "shebang"),
        ("sc_dis.sh", "# shellcheck disable=SC1090\nsource ./env.sh\n", "shellcheck"),
        (
            "sc_multi.sh",
            "# shellcheck disable=SC1090,SC1091 source=./lib.sh\nsource ./lib.sh\n",
            "shellcheck",
        ),
        ("sc_src.sh", "# shellcheck source=./lib.sh\nsource ./lib.sh\n", "shellcheck"),
        ("spdx_sh.sh", "# SPDX-License-Identifier: Apache-2.0\necho ok\n", "spdx-license"),
        ("cli.mjs", "#!/usr/bin/env node\nexport const x = 1;\n", "shebang"),
        ("eslint_next.ts", "// eslint-disable-next-line no-console\nconsole.log(1);\n", "eslint"),
        (
            "eslint_multi.ts",
            "// eslint-disable-next-line no-console, react-hooks/exhaustive-deps\nconsole.log(1);\n",
            "eslint",
        ),
        ("eslint_block.ts", "/* eslint-disable */\nconst x = 1;\n/* eslint-enable */\n", "eslint"),
        ("eslint_line.ts", "const x = 1; // eslint-disable-line no-unused-vars\n", "eslint"),
        (
            "eslint_jsx.tsx",
            "export const A = () => (\n  <div>\n    {/* eslint-disable-next-line @next/next/no-img-element */}\n    <img src='/a.png' />\n  </div>\n);\n",
            "eslint",
        ),
        (
            "ts_expect.ts",
            "// @ts-expect-error\nconst x: number = 'a';\n",
            "ts-expect-error",
        ),
        ("ts_ref.ts", '/// <reference types="next" />\nexport const x = 1;\n', "ts-reference"),
        ("prettier.ts", "// prettier-ignore\nconst m = [1,2,3];\n", "prettier-ignore"),
        ("c8_ign.ts", "/* c8 ignore next 3 */\nexport const x = 1;\n", "coverage-ignore"),
        ("istanbul_ign.ts", "/* istanbul ignore if */\nexport const x = 1;\n", "coverage-ignore"),
        (
            "wp_chunk.ts",
            'export const p = import(/* webpackChunkName: "chart" */ "./c");\n',
            "bundler-magic",
        ),
        (
            "wp_ignore.ts",
            'export const p = import(/* webpackIgnore: true */ "./c");\n',
            "bundler-magic",
        ),
        (
            "wp_prio.ts",
            'export const p = import(/* webpackFetchPriority: "low" */ "./c");\n',
            "bundler-magic",
        ),
        (
            "wp_multi.ts",
            'export const p = import(/* webpackChunkName: "c", webpackIgnore: true */ "./c");\n',
            "bundler-magic",
        ),
        (
            "turbo_ign.ts",
            'export const p = import(/* turbopackIgnore: true */ "./c");\n',
            "bundler-magic",
        ),
        ("vite_ign.ts", 'export const p = import(/* @vite-ignore */ "./c");\n', "bundler-magic"),
        ("pure.ts", "export const v = /*#__PURE__*/ make();\n", "bundler-magic"),
        (
            "spdx_ts.ts",
            "// SPDX-License-Identifier: Apache-2.0\nexport const x = 1;\n",
            "spdx-license",
        ),
        (
            "spdx_block.ts",
            "/*\n * SPDX-License-Identifier: Apache-2.0\n */\nexport const x = 1;\n",
            "spdx-license",
        ),
    ],
)
def test_allowed_directives_are_excluded(
    tmp_path: Path,
    filename: str,
    source: str,
    expected_rule: str,
) -> None:
    _write(tmp_path, filename, source)
    summary = cc.scan_repository(tmp_path)
    assert summary.counts_by_file == {}
    assert summary.comments == []
    assert summary.excluded_directives_by_rule.get(expected_rule, 0) >= 1


@pytest.mark.parametrize(
    ("filename", "source"),
    [
        ("late_shebang.py", "x = 1\n#!/usr/bin/env python3\n"),
        ("late_encoding.py", "x = 1\ny = 2\n# -*- coding: utf-8 -*-\n"),
        ("prose_noqa.py", "# this mentions noqa in prose\nx = 1\n"),
        ("prose_fmt.py", "# fmt: please keep aligned\nx = 1\n"),
        ("prose_pyright.py", "# pyright: explain why this matters\nx = 1\n"),
        ("ts_ignore.ts", "// @ts-ignore\nconst x: number = 'a';\n"),
        ("ts_nocheck.ts", "// @ts-nocheck\nexport const x = 1;\n"),
        ("wrong_lang.py", "# eslint-disable-next-line no-console\nx = 1\n"),
        ("wrong_lang.ts", "// noqa: E501\nexport const x = 1;\n"),
        ("wrong_lang.sh", "# noqa: S603\necho ok\n"),
        (
            "smuggled_magic.ts",
            'export const p = import(/* webpackIgnore: true, keep this note */ "./c");\n',
        ),
        ("line_magic.ts", "// #__PURE__ is not a line directive\nexport const x = 1;\n"),
        ("noqa_because.py", "x = 1  # noqa: E501 because line is long\n"),
        ("noqa_dash.py", "x = 1  # noqa: S603 - fixed command\n"),
        ("noqa_ddash.py", "x = 1  # noqa: S608 -- placeholders only\n"),
        ("noqa_emdash.py", "x = 1  # noqa: S311 — deterministic\n"),
        ("noqa_bare_prose.py", "x = 1  # noqa legacy excuse\n"),
        ("type_ignore_prose.py", "x = 1  # type: ignore[attr-defined] legacy\n"),
        ("type_ignore_dash.py", "x = 1  # type: ignore - legacy\n"),
        ("type_ignore_bad_code.py", "x = 1  # type: ignore[not a code]\n"),
        ("type_ignore_empty.py", "x = 1  # type: ignore[]\n"),
        ("chained_with_prose.py", "x = 1  # type: ignore[arg-type]  # because legacy\n"),
        ("pyright_prose.py", "x = 1  # pyright: ignore[reportMissingImports] optional dep\n"),
        ("pyright_mode_prose.py", "# pyright: strict -- legacy\nx = 1\n"),
        ("mypy_prose.py", "# mypy: disallow-untyped-defs because dynamic\nx = 1\n"),
        ("mypy_single_word.py", "# mypy: legacy\nx = 1\n"),
        ("pragma_prose.py", "if cond:  # pragma: no cover - guarded by required=True\n    pass\n"),
        ("fmt_prose.py", "# fmt: off - keep table aligned\nx = [1, 2]\n"),
        ("isort_prose.py", "import os  # isort: skip because circular\n"),
        ("ruff_prose.py", "# ruff: noqa: S603 - fixed tool\nimport subprocess\n"),
        ("ruff_fmt_prose.py", "# ruff: format: off keep aligned\nx = 1\n"),
        ("pylint_prose.py", "x = 1  # pylint: disable=invalid-name because legacy\n"),
        ("encoding_prose.py", "# -*- coding: utf-8 -*- legacy file\nx = 1\n"),
        ("encoding_prefix.py", "# note about coding=utf-8\nx = 1\n"),
        ("trailing_shebang.py", "x = 1  #!/usr/bin/env python3\n"),
        (
            "eslint_reason.ts",
            "// eslint-disable-next-line react-hooks/set-state-in-effect -- reason\nexport const x = 1;\n",
        ),
        (
            "eslint_space_prose.ts",
            "// eslint-disable-next-line no-console because debugging\nconsole.log(1);\n",
        ),
        ("eslint_bare_reason.ts", "/* eslint-disable -- whole section */\nexport const x = 1;\n"),
        (
            "eslint_block_multiline.ts",
            "/* eslint-disable no-alert -- whole paragraph\n * second line prose\n */\nexport const x = 1;\n",
        ),
        (
            "eslint_block_second_line.ts",
            "/* eslint-disable no-alert\n * second line prose\n */\nexport const x = 1;\n",
        ),
        ("ts_expect_reason.ts", "// @ts-expect-error reason\nconst x: number = 'a';\n"),
        ("ts_expect_colon.ts", "// @ts-expect-error: reason\nconst x: number = 'a';\n"),
        ("ts_ref_prose.ts", '/// <reference types="next" /> extra note\nexport const x = 1;\n'),
        ("ts_ref_bad_attr.ts", '/// <reference note="hidden comment" />\nexport const x = 1;\n'),
        ("prettier_prose.ts", "// prettier-ignore keep matrix\nexport const m = [1, 2];\n"),
        ("c8_prose.ts", "/* c8 ignore next -- defensive check */\nexport const x = 1;\n"),
        ("istanbul_prose.ts", "/* istanbul ignore next unreachable */\nexport const x = 1;\n"),
        ("pure_suffix.ts", "export const v = /* #__PURE__ trailing explanation */ make();\n"),
        ("vite_suffix.ts", 'export const p = import(/* @vite-ignore dynamic path */ "./c");\n'),
        (
            "webpack_kv_suffix.ts",
            'export const p = import(/* webpackIgnore: true because dynamic */ "./c");\n',
        ),
        (
            "webpack_chunk_sentence.ts",
            'export const p = import(/* webpackChunkName: "secret note here" */ "./c");\n',
        ),
        ("sc_prose.sh", "# shellcheck disable=SC1090 because dynamic\nsource ./env.sh\n"),
        ("sc_hash_prose.sh", "# shellcheck disable=SC1090 # dynamic\nsource ./env.sh\n"),
        ("spdx_prose.py", "# SPDX-License-Identifier: Apache-2.0 because forked\nx = 1\n"),
        (
            "spdx_block_extra.ts",
            "/*\n * SPDX-License-Identifier: Apache-2.0\n * second line hack note\n */\nexport const x = 1;\n",
        ),
        ("spdx_non_header_py.py", "x = 1\n# SPDX-License-Identifier: Apache-2.0\n"),
        ("copyright_non_header_py.py", "x = 1\n# Copyright (c) 2026 Engram\n"),
        (
            "licensed_non_header_py.py",
            "x = 1\n# Licensed under the Apache License, Version 2.0\n",
        ),
        ("copyright_trailing_py.py", "x = 1  # Copyright (c) 2026 Engram\n"),
        ("spdx_non_header_ts.ts", "export const x = 1;\n// SPDX-License-Identifier: Apache-2.0\n"),
    ],
)
def test_non_allowlisted_comments_are_still_counted(
    tmp_path: Path,
    filename: str,
    source: str,
) -> None:
    _write(tmp_path, filename, source)
    summary = cc.scan_repository(tmp_path)
    assert summary.counts_by_file == {filename: 1}


def test_python_strings_and_docstrings_are_not_counted(tmp_path: Path) -> None:
    source = (
        '"""Module docstring\n'
        "# not a comment\n"
        '"""\n'
        "def greet(name: str) -> str:\n"
        '    """Return greeting."""\n'
        '    pattern = "# not a comment"\n'
        "    multi = '''\n"
        "    # also not a comment\n"
        "    '''\n"
        "    # real full-line comment\n"
        "    return f'{pattern}{multi}{name}'  # real trailing comment\n"
    )
    _write(tmp_path, "mod.py", source)
    summary = cc.scan_repository(tmp_path)
    assert summary.counts_by_file == {"mod.py": 2}
    assert [(c.line, c.kind, c.text) for c in summary.comments] == [
        (10, "full-line", "# real full-line comment"),
        (11, "trailing", "# real trailing comment"),
    ]
    assert summary.removable_lines == 1
    assert summary.python_docstrings == 2
    assert summary.python_docstring_lines == 4


def test_shell_state_machine_skips_heredocs_strings_and_expansions(tmp_path: Path) -> None:
    script = (
        "#!/usr/bin/env bash\n"
        "# real shell comment\n"
        "echo 'single # not a comment'\n"
        'echo "double # not a comment"\n'
        "echo $'ansi \\' # not a comment'\n"
        "echo escaped\\#hash word#hash key=#val $# ${#arr[@]} ${x:- # inside param}\n"
        "x=$(( 16#ff << 2 ))\n"
        "(( x = 1 << 3 ))\n"
        "cat <<< '# here-string not comment'\n"
        "cat <<'EOF' # trailing on heredoc opener\n"
        "# inside quoted heredoc\n"
        "  # indented inside heredoc\n"
        "EOF\n"
        "cat <<-INDENT\n"
        "\t# inside tab-stripped heredoc\n"
        "\t\tINDENT\n"
        "out=\"$(python3 - <<'PY'\n"
        "# python comment inside nested cmd_subst heredoc\n"
        "print('ok')\n"
        "PY\n"
        ')"\n'
        "cmd <<FIRST <<SECOND\n"
        "# in first\n"
        "FIRST\n"
        "# in second\n"
        "SECOND\n"
        'if [[ "$tag" =~ ^v[0-9]+$ ]]; then\n'
        "  # comment right after double-bracket dollar anchor\n"
        "  echo ok\n"
        "fi\n"
    )
    _write(tmp_path, "deploy/test.sh", script)
    summary = cc.scan_repository(tmp_path)
    assert [(c.line, c.kind, c.text) for c in summary.comments] == [
        (2, "full-line", "# real shell comment"),
        (10, "trailing", "# trailing on heredoc opener"),
        (28, "full-line", "# comment right after double-bracket dollar anchor"),
    ]
    assert summary.excluded_directives_by_rule == {"shebang": 1}
    assert summary.removable_lines == 2


def test_ts_tsx_js_scanner_handles_jsx_regex_templates_and_jsdoc(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "web/view.tsx",
        "/**\n"
        " * JSDoc summary\n"
        " * @example // not a separate comment\n"
        " */\n"
        "export function View(n: number) {\n"
        "  const url = 'https://example.com/#frag';\n"
        "  const block = '/* fake */ // fake';\n"
        "  const re = /https:\\/\\/example\\.com/g;\n"
        "  const tpl = `a // b ${/* inner */ n} /* c */`;\n"
        "  return (\n"
        "    <div>\n"
        "      http://jsx-text /* not comment */\n"
        "      {/* standalone jsx comment */}\n"
        "      <span>{url}{block}{re.source}{tpl} {/* inline jsx */}</span>\n"
        "      {/* eslint-disable-next-line @next/next/no-img-element */}\n"
        "      <img src='/x.png' />\n"
        "    </div>\n"
        "  );\n"
        "}\n",
    )
    _write(tmp_path, "web/mod.cjs", "// commonjs line\nmodule.exports = 1;\n")
    _write(tmp_path, "web/mod.mjs", "export const v = 1; // trailing esm\n")
    _write(tmp_path, "web/mod.js", "/* a */ /* b */\nconst k = 1;\n")

    summary = cc.scan_repository(tmp_path)
    assert summary.counts_by_file == {
        "web/mod.cjs": 1,
        "web/mod.js": 2,
        "web/mod.mjs": 1,
        "web/view.tsx": 4,
    }
    view_comments = [c for c in summary.comments if c.path == "web/view.tsx"]
    assert [(c.line, c.end_line, c.kind) for c in view_comments] == [
        (1, 4, "full-line"),
        (9, 9, "trailing"),
        (13, 13, "full-line"),
        (14, 14, "trailing"),
    ]
    assert summary.removable_lines_by_file == {
        "web/mod.cjs": 1,
        "web/mod.js": 1,
        "web/view.tsx": 5,
    }
    assert summary.removable_lines == 7


def test_skipped_paths_and_sql_reporting(tmp_path: Path) -> None:
    _write(tmp_path, "apps/web/lib/api-schema.ts", "// generated schema\nexport type X = 1;\n")
    _write(tmp_path, "apps/web/next-env.d.ts", "// next generated\n")
    _write(tmp_path, "apps/web/workspace/global-market-geometry.ts", "// generated map\n")
    _write(tmp_path, "contracts/generated.ts", "// contract\n")
    _write(tmp_path, "apps/web/node_modules/pkg/index.js", "// vendor\n")
    _write(tmp_path, "apps/web/.next/chunk.js", "// build\n")
    _write(tmp_path, "dist/bundle.js", "// dist\n")
    _write(tmp_path, "build/out.py", "# build\n")
    _write(
        tmp_path, "backend/src/trading_max/synthesis/_pi/node_modules/pi/index.mjs", "// vendor\n"
    )
    _write(
        tmp_path,
        "backend/migrations/0001_init.sql",
        "-- migration note\n"
        "CREATE TABLE t (x TEXT DEFAULT '-- not comment');\n"
        "/* block\n"
        "   note */\n",
    )
    _write(tmp_path, "clean.py", "VALUE = 1\n")

    assert cc.should_skip_path("uv.lock")
    assert cc.should_skip_path("apps/web/package-lock.json")
    assert cc.should_skip_path("apps/web/custom.lock.json")

    summary = cc.scan_repository(tmp_path)
    assert summary.files_scanned == 1
    assert summary.counts_by_file == {}
    assert summary.sql_comments == 2
    assert summary.sql_comment_lines == 3


def test_ratchet_enforces_no_increase_no_new_commented_file_and_no_stale_entry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = tmp_path / "comment-baseline.json"
    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _write(tmp_path, "b.py", "# only\ny = 2\n")

    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 2, "b.py": 1}

    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0

    _write(tmp_path, "a.py", "# c1\n# c2\n# c3\nx = 1\n")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert "increased from 2 to 3: a.py" in capsys.readouterr().err

    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _write(tmp_path, "new_file.ts", "// forbidden\nexport const z = 1;\n")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert "New commented file (found 1, expected 0): new_file.ts" in capsys.readouterr().err

    (tmp_path / "new_file.ts").unlink()
    _write(tmp_path, "a.py", "# c1\nx = 1\n")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert "Stale comment baseline for a.py (recorded 2, found 1)" in capsys.readouterr().err

    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    (tmp_path / "b.py").unlink()
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert "Stale comment baseline for b.py (recorded 1, found 0)" in capsys.readouterr().err

    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 2}
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0

    baseline.write_text(json.dumps({"a.py": 2, "zero.py": 0}), encoding="utf-8")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert "must be positive" in capsys.readouterr().err


def test_report_flag_writes_structured_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(tmp_path, "sample.py", "# top\nx = 1  # side\n")
    report_path = tmp_path / "out" / "report.json"

    exit_code = cc.main(["--root", str(tmp_path), "--report", str(report_path)])
    assert exit_code == 0
    capsys.readouterr()

    stdout_exit = cc.main(["--root", str(tmp_path), "--report"])
    assert stdout_exit == 0
    stdout_payload = json.loads(capsys.readouterr().out)

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert stdout_payload == payload
    assert payload["summary"]["counted_comments"] == 2
    assert payload["summary"]["full_line_comments"] == 1
    assert payload["summary"]["trailing_comments"] == 1
    assert payload["summary"]["removable_lines"] == 1
    assert payload["comments"] == [
        {
            "path": "sample.py",
            "line": 1,
            "end_line": 1,
            "language": "python",
            "kind": "full-line",
            "text": "# top",
        },
        {
            "path": "sample.py",
            "line": 2,
            "end_line": 2,
            "language": "python",
            "kind": "trailing",
            "text": "# side",
        },
    ]


def test_update_baseline_refuses_increases_new_files_and_missing_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    baseline = tmp_path / "comment-baseline.json"
    _write(tmp_path, "new.py", "# added\nx = 1\n")

    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 1
    assert not baseline.exists()
    capsys.readouterr()

    baseline.write_text("{}\n", encoding="utf-8")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 1
    assert json.loads(baseline.read_text(encoding="utf-8")) == {}
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 1
    capsys.readouterr()

    baseline.unlink()
    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _write(tmp_path, "b.py", "# c1\ny = 2\n")
    (tmp_path / "new.py").unlink()
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 2, "b.py": 1}

    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 1
    capsys.readouterr()

    _write(tmp_path, "a.py", "# c1\n# c2\n# c3\nx = 1\n")
    _write(tmp_path, "b.py", "y = 2\n")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 1
    assert "a.py" in capsys.readouterr().err
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 2, "b.py": 1}

    baseline.write_text(json.dumps({"a.py": 2, "zero.py": 0}), encoding="utf-8")
    _write(tmp_path, "a.py", "# c1\nx = 1\n")
    _write(tmp_path, "zero.py", "# oops\n")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 1
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 2, "zero.py": 0}
    capsys.readouterr()

    (tmp_path / "zero.py").unlink()
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--update-baseline"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"a.py": 1}


def _git(repo: Path, *args: str) -> str:
    git = shutil.which("git")
    assert git is not None
    completed = subprocess.run(  # noqa: S603
        [git, *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout.strip()


def test_base_ref_rejects_raised_or_added_baseline_entries(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.com")

    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial without baseline")
    no_baseline_sha = _git(tmp_path, "rev-parse", "HEAD")

    baseline = tmp_path / "tools" / "comment-baseline.json"
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "add initial baseline")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                no_baseline_sha,
            ]
        )
        == 0
    )
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    capsys.readouterr()

    _git(tmp_path, "checkout", "-b", "feature")
    _write(tmp_path, "a.py", "# c1\n# c2\n# c3\nx = 1\n")
    baseline.write_text('{\n  "a.py": 3\n}\n', encoding="utf-8")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline)]) == 0
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    assert "a.py" in capsys.readouterr().err

    baseline.write_text('{\n  "a.py": 5\n}\n', encoding="utf-8")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--update-baseline",
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    capsys.readouterr()

    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _write(tmp_path, "added.py", "# sneak\ny = 1\n")
    baseline.write_text('{\n  "a.py": 2,\n  "added.py": 1\n}\n', encoding="utf-8")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    assert "added.py" in capsys.readouterr().err

    (tmp_path / "added.py").unlink()
    _write(tmp_path, "a.py", "# c1\nx = 1\n")
    baseline.write_text('{\n  "a.py": 1\n}\n', encoding="utf-8")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 0
    )


@pytest.mark.parametrize(
    ("name", "script", "expected"),
    [
        (
            "ansi_c_simple",
            "cat <<$'EOF'\n# body\nEOF\n# after real\n",
            [(4, "full-line", "# after real")],
        ),
        (
            "ansi_c_strip_tabs",
            "cat <<-$'EOF'\n\t# body\n\t\tEOF\n# after strip\n",
            [(4, "full-line", "# after strip")],
        ),
        (
            "ansi_c_escapes",
            "cat <<$'E\\tF'\n# body\nE\tF\n"
            "cat <<$'E\\'F'\n# body\nE'F\n"
            "cat <<$'E\\x41F'\n# body\nEAF\n"
            "cat <<$'E\\101F'\n# body\nEAF\n"
            "cat <<$'E\\\\F'\n# body\nE\\F\n"
            "# after escapes\n",
            [(16, "full-line", "# after escapes")],
        ),
        (
            "locale_dquote",
            'cat <<$"EOF"\n# body\nEOF\n# after locale\n',
            [(4, "full-line", "# after locale")],
        ),
        (
            "partial_and_escaped_delims",
            "cat <<E'O'F\n# b1\nEOF\n"
            "cat <<E$'O'F\n# b2\nEOF\n"
            'cat <<E"O"F\n# b3\nEOF\n'
            "cat <<\\EOF\n# b4\nEOF\n"
            "# after mixed\n",
            [(13, "full-line", "# after mixed")],
        ),
        (
            "empty_quoted_delims",
            "cat <<''\n# b1\n\ncat <<$''\n# b2\n\n# after empty\n",
            [(7, "full-line", "# after empty")],
        ),
        (
            "line_continued_heredoc_operator_and_delim",
            "cat <<E\\\nOF\n# b1\nEOF\n"
            "cat <<\\\nEOF\n# b2\nEOF\n"
            "cat <\\\n<EOF\n# b3\nEOF\n"
            "cat <<-\\\nEOF\n\t# b4\n\tEOF\n"
            "# after cont heredoc\n",
            [(17, "full-line", "# after cont heredoc")],
        ),
        (
            "multiline_double_bracket",
            "if [[ a == a &&\n"
            "# conditional comment\n"
            "b == b ]]; then :; fi\n"
            "if [[\n"
            "  # leading bracket comment\n"
            "  a == a # trailing operand comment\n"
            "  # before close\n"
            "]]; then :; fi\n"
            "if [[ ((\n"
            "  # nested group comment\n"
            "  a == a\n"
            ")) ]]; then :; fi\n"
            'x="a # b"; if [[ $x =~ (a # b) ]]; then :; fi\n',
            [
                (2, "full-line", "# conditional comment"),
                (5, "full-line", "# leading bracket comment"),
                (6, "trailing", "# trailing operand comment"),
                (7, "full-line", "# before close"),
                (10, "full-line", "# nested group comment"),
            ],
        ),
        (
            "multiline_parens_subshells_and_arrays",
            "(\n"
            "  # subshell comment\n"
            "  echo a\n"
            ")\n"
            "((\n"
            "  # nested subshell comment\n"
            "  echo a\n"
            ");\n"
            "  # second nested comment\n"
            "  echo b\n"
            ")\n"
            "arr=(\n"
            "  one # element comment\n"
            "  # array line comment\n"
            "  two\n"
            ")\n",
            [
                (2, "full-line", "# subshell comment"),
                (6, "full-line", "# nested subshell comment"),
                (9, "full-line", "# second nested comment"),
                (13, "trailing", "# element comment"),
                (14, "full-line", "# array line comment"),
            ],
        ),
        (
            "line_continued_commands",
            "echo a \\\n"
            "  # after space continuation\n"
            "echo b\n"
            "true && \\\n"
            "# after operator continuation\n"
            "echo ok\n"
            "echo a \\\n"
            "  b # trailing after continuation\n"
            "echo foo\\\n"
            "#not_a_comment\n",
            [
                (2, "full-line", "# after space continuation"),
                (5, "full-line", "# after operator continuation"),
                (8, "trailing", "# trailing after continuation"),
            ],
        ),
    ],
)
def test_shell_heredocs_and_multiline_constructs(
    tmp_path: Path,
    name: str,
    script: str,
    expected: list[tuple[int, str, str]],
) -> None:
    bash = shutil.which("bash")
    if bash is not None:
        syntax = subprocess.run(  # noqa: S603
            [bash, "-n"], input=script, capture_output=True, text=True
        )
        assert syntax.returncode == 0, f"{name} failed bash -n: {syntax.stderr}"
    _write(tmp_path, f"{name}.sh", script)
    summary = cc.scan_repository(tmp_path)
    assert [(c.line, c.kind, c.text) for c in summary.comments] == expected


def test_js_ts_crlf_and_non_ascii_classification_and_removable_lines(tmp_path: Path) -> None:
    (tmp_path / "emoji.ts").write_bytes("const icon = '🚀';\n// only\n".encode())
    (tmp_path / "crlf.ts").write_bytes(b"const a = 1;\r\n// only\r\n")
    (tmp_path / "mixed.tsx").write_bytes(
        (
            "const family = '👨\u200d👩\u200d👧\u200d👦';\r\n"
            "export const View = () => (\r\n"
            "  <div>\r\n"
            "    {/* standalone jsx */}\r\n"
            "    <span>{family} {/* inline jsx */}</span>\r\n"
            "    {\r\n"
            "      /* eslint-disable-next-line no-console */\r\n"
            "      /* removable interior */\r\n"
            "    }\r\n"
            "  </div>\r\n"
            ");\r\n"
            "/*#__PURE__*/ /* kept line */\r\n"
            "/* multi\r\n"
            "   🚀 block */\r\n"
            "const z = '🎉'; // trailing\r\n"
        ).encode()
    )

    summary = cc.scan_repository(tmp_path)
    by_file = {
        path: [(c.line, c.end_line, c.kind, c.text) for c in summary.comments if c.path == path]
        for path in ("emoji.ts", "crlf.ts", "mixed.tsx")
    }
    assert by_file["emoji.ts"] == [(2, 2, "full-line", "// only")]
    assert summary.removable_lines_by_file["emoji.ts"] == 1

    assert by_file["crlf.ts"] == [(2, 2, "full-line", "// only")]
    assert summary.removable_lines_by_file["crlf.ts"] == 1

    assert by_file["mixed.tsx"] == [
        (4, 4, "full-line", "/* standalone jsx */"),
        (5, 5, "trailing", "/* inline jsx */"),
        (8, 8, "full-line", "/* removable interior */"),
        (12, 12, "trailing", "/* kept line */"),
        (13, 14, "full-line", "/* multi\r\n   🚀 block */"),
        (15, 15, "trailing", "// trailing"),
    ]
    assert summary.removable_lines_by_file["mixed.tsx"] == 4


def test_explicit_path_skips_preserve_first_party_folders_and_extensionless_shell(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "backend/benchmarks/case.py", "# first-party benchmark\nx = 1\n")
    _write(tmp_path, "backend/src/runtime/mod.py", "# first-party runtime\nx = 1\n")
    _write(tmp_path, "backend/src/snapshots/mod.py", "# first-party snapshots\nx = 1\n")
    _write(tmp_path, "backend/src/outputs/mod.py", "# first-party outputs\nx = 1\n")
    _write(tmp_path, "backend/src/build/mod.py", "# first-party build\nx = 1\n")
    _write(tmp_path, "backend/src/dist/mod.py", "# first-party dist\nx = 1\n")
    _write(tmp_path, "backend/src/target/mod.py", "# first-party target\nx = 1\n")
    _write(
        tmp_path, "apps/web/lib/coverage/mod.ts", "// first-party coverage\nexport const x = 1;\n"
    )
    _write(tmp_path, "deploy/bin/helper", "#!/usr/bin/env bash\n# shell helper\necho ok\n")
    _write(tmp_path, "NOTES", "# plain text file\n")

    _write(tmp_path, "benchmarks/scratch.py", "# skipped root benchmark\n")
    _write(tmp_path, "runtime/state.py", "# skipped root runtime\n")
    _write(tmp_path, "snapshots/snap.py", "# skipped root snapshot\n")
    _write(tmp_path, "outputs/out.py", "# skipped root output\n")
    _write(tmp_path, "target/gen.py", "# skipped root target\n")
    _write(tmp_path, "coverage/report.js", "// skipped root coverage\n")
    _write(tmp_path, "apps/web/coverage/lcov.js", "// skipped web coverage\n")

    summary = cc.scan_repository(tmp_path)
    assert summary.counts_by_file == {
        "apps/web/lib/coverage/mod.ts": 1,
        "backend/benchmarks/case.py": 1,
        "backend/src/build/mod.py": 1,
        "backend/src/dist/mod.py": 1,
        "backend/src/outputs/mod.py": 1,
        "backend/src/runtime/mod.py": 1,
        "backend/src/snapshots/mod.py": 1,
        "backend/src/target/mod.py": 1,
        "deploy/bin/helper": 1,
    }
    assert summary.excluded_directives_by_rule == {"shebang": 1}


def test_delete_comment_skill_snippets_compile_and_include_required_args() -> None:
    skill_text = (cc.TOOL_ROOT / ".agents" / "skills" / "delete-comment" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    python_snippets = re.findall(r"uv run python -c '\n(.*?)\n[ \t]*'", skill_text, flags=re.DOTALL)
    assert len(python_snippets) == 2
    for snippet in python_snippets:
        compile(textwrap.dedent(snippet), "SKILL.md", "exec")

    invocations = list(re.finditer(r"python\s+tools/check_release_scope\.py([^\n`]*)", skill_text))
    assert invocations
    for match in invocations:
        assert "--base" in match.group(1)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.com")


def _extract_ci_comment_ratchet_run() -> tuple[dict[str, str], str]:
    ci_text = (cc.TOOL_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    lines = ci_text.splitlines()
    start = next(idx for idx, line in enumerate(lines) if line.strip() == "- name: Comment ratchet")
    env_map: dict[str, str] = {}
    run_lines: list[str] = []
    idx = start + 1
    while idx < len(lines):
        line = lines[idx]
        if line.startswith("      - ") and line.strip().startswith("- "):
            break
        if line == "        env:":
            idx += 1
            while idx < len(lines) and lines[idx].startswith("          "):
                key, _, value = lines[idx].strip().partition(":")
                env_map[key.strip()] = value.strip()
                idx += 1
            continue
        if line == "        run: |":
            idx += 1
            while idx < len(lines) and (lines[idx].startswith("          ") or lines[idx] == ""):
                run_lines.append(lines[idx][10:] if lines[idx].startswith("          ") else "")
                idx += 1
            break
        idx += 1
    assert run_lines
    return env_map, "\n".join(run_lines) + "\n"


def test_base_ref_uses_fixed_repo_path_and_rejects_symlinks_and_moved_baseline(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_git_repo(tmp_path)
    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial without baseline")
    no_baseline_sha = _git(tmp_path, "rev-parse", "HEAD")

    baseline = tmp_path / "tools" / "comment-baseline.json"
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--init-baseline",
                "--base-ref",
                no_baseline_sha,
            ]
        )
        == 0
    )
    init_out = capsys.readouterr().out
    assert "tools/comment-baseline.json" in init_out
    assert "first baseline" in init_out.lower()

    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "add initial baseline")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")

    assert cc.main(["--root", str(tmp_path), "--base-ref", no_baseline_sha]) == 0
    first_out = capsys.readouterr().out
    assert "tools/comment-baseline.json" in first_out
    assert "first baseline" in first_out.lower()

    _write(tmp_path, "a.py", "# c1\n# c2\n# c3\nx = 1\n")
    alt_baseline = _write(tmp_path, "tools/alt-baseline.json", '{\n  "a.py": 3\n}\n')
    baseline.unlink()
    baseline.symlink_to(alt_baseline.name)

    resolved_sha, resolved_base = cc.load_base_baseline(tmp_path, base_sha)
    assert resolved_sha == base_sha
    assert resolved_base == {"a.py": 2}

    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    sym_err = capsys.readouterr().err
    assert "symlink" in sym_err.lower()

    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(alt_baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    moved_err = capsys.readouterr().err
    assert "a.py" in moved_err
    assert "first baseline" not in moved_err.lower()

    baseline.unlink()
    baseline.symlink_to("missing-target.json")
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 1
    assert "symlink" in capsys.readouterr().err.lower()

    baseline.unlink()
    alt_baseline.unlink()
    (tmp_path / "tools").rmdir()
    _write(tmp_path, "alt_tools/comment-baseline.json", '{\n  "a.py": 3\n}\n')
    (tmp_path / "tools").symlink_to("alt_tools")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    assert "symlink" in capsys.readouterr().err.lower()

    (tmp_path / "tools").unlink()
    _write(tmp_path, "tools/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    (tmp_path / "tools" / "comment-baseline.json").unlink()
    (tmp_path / "tools" / "comment-baseline.json").symlink_to("../alt_tools/comment-baseline.json")
    _git(tmp_path, "add", "tools/comment-baseline.json", "alt_tools/comment-baseline.json")
    _git(tmp_path, "commit", "-m", "commit symlink baseline")
    symlink_base_sha = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tools" / "comment-baseline.json").unlink()
    _write(tmp_path, "tools/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                symlink_base_sha,
            ]
        )
        == 1
    )
    assert "not a regular file" in capsys.readouterr().err.lower()

    (tmp_path / "tools" / "comment-baseline.json").unlink()
    (tmp_path / "tools").rmdir()
    (tmp_path / "tools").symlink_to("alt_tools")
    _git(tmp_path, "add", "tools")
    _git(tmp_path, "commit", "-m", "commit symlink tools directory")
    symlink_dir_base_sha = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "tools").unlink()
    _write(tmp_path, "tools/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--base-ref",
                symlink_dir_base_sha,
            ]
        )
        == 1
    )
    assert "not a directory" in capsys.readouterr().err.lower()

    (tmp_path / "elsewhere" / "nested").mkdir(parents=True)
    _write(tmp_path, "elsewhere/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    (tmp_path / "tools" / "sub").symlink_to("../elsewhere/nested")
    traversal = tmp_path / "tools" / "sub" / ".." / "comment-baseline.json"
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(traversal),
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    assert "symlink" in capsys.readouterr().err.lower()


def test_base_ref_compares_directly_without_merge_base_for_pr_and_non_ff_push(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_git_repo(tmp_path)
    _write(tmp_path, "a.py", "# c1\n# c2\nx = 1\n")
    _write(tmp_path, "tools/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "ancestor with 2")
    ancestor_sha = _git(tmp_path, "rev-parse", "HEAD")

    _write(tmp_path, "a.py", "# c1\nx = 1\n")
    _write(tmp_path, "tools/comment-baseline.json", '{\n  "a.py": 1\n}\n')
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "main lowered to 1")
    previous_main_sha = _git(tmp_path, "rev-parse", "HEAD")

    _git(tmp_path, "checkout", "-b", "rewritten", ancestor_sha)
    _write(tmp_path, "other.py", "y = 2\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "diverged branch still at 2")

    assert cc.main(["--root", str(tmp_path), "--base-ref", previous_main_sha]) == 1
    err = capsys.readouterr().err
    assert "a.py" in err
    assert previous_main_sha[:12] in err
    assert ancestor_sha[:12] not in err


def test_ci_comment_ratchet_step_fetches_shallow_base_for_every_event(tmp_path: Path) -> None:
    ci_text = (cc.TOOL_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    ci_workflow = yaml.safe_load(ci_text)
    comment_ratchet_jobs = [
        job
        for job in ci_workflow["jobs"].values()
        if any(step.get("name") == "Comment ratchet" for step in job.get("steps", []))
    ]
    assert len(comment_ratchet_jobs) == 1
    for step in comment_ratchet_jobs[0]["steps"]:
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert step.get("with", {}).get("fetch-depth") != 0

    env_map, run_script = _extract_ci_comment_ratchet_run()
    assert env_map["EVENT_NAME"] == "${{ github.event_name }}"
    assert env_map["PR_BASE_SHA"] == "${{ github.event.pull_request.base.sha }}"
    assert env_map["PUSH_BEFORE_SHA"] == "${{ github.event.before }}"

    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")

    seed = tmp_path / "seed"
    _init_git_repo(seed)
    _git(seed, "remote", "add", "origin", origin.as_uri())

    _write(seed, "a.py", "# c1\n# c2\nx = 1\n")
    _write(seed, "tools/comment-baseline.json", '{\n  "a.py": 2\n}\n')
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "ancestor 2")
    ancestor_sha = _git(seed, "rev-parse", "HEAD")

    _write(seed, "a.py", "# c1\nx = 1\n")
    _write(seed, "tools/comment-baseline.json", '{\n  "a.py": 1\n}\n')
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "main lowered 1")
    before_main_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-u", "origin", "main")

    _git(seed, "checkout", "-b", "pr-branch", ancestor_sha)
    _write(seed, "other.py", "z = 1\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "pr stale at 2")
    _git(seed, "push", "origin", "pr-branch")

    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    npm_shim = shim_dir / "npm"
    npm_shim.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    npm_shim.chmod(0o755)
    uv_shim = shim_dir / "uv"
    uv_shim.write_text(
        f'#!/bin/sh\nshift 2\nscript="$1"\nshift\n'
        f'exec "{sys.executable}" "{cc.TOOL_ROOT}/$script" --root "$PWD" "$@"\n',
        encoding="utf-8",
    )
    uv_shim.chmod(0o755)

    bash = shutil.which("bash")
    assert bash is not None

    def run_ci_step(clone_dir: Path, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = f"{shim_dir}:{env.get('PATH', '')}"
        env.update(
            {
                "EVENT_NAME": "",
                "PR_BASE_REF": "",
                "PR_BASE_SHA": "",
                "PUSH_BEFORE_SHA": "",
                "DEFAULT_BRANCH": "main",
                "CURRENT_REF": "refs/heads/main",
            }
        )
        env.update(extra_env)
        return subprocess.run(  # noqa: S603
            [bash, "-eo", "pipefail", "-c", run_script],
            cwd=clone_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    pr_clone = tmp_path / "pr-clone"
    _git(tmp_path, "clone", "--depth=1", "--branch", "pr-branch", origin.as_uri(), str(pr_clone))
    pr_res = run_ci_step(
        pr_clone,
        {
            "EVENT_NAME": "pull_request",
            "PR_BASE_REF": "main",
            "PR_BASE_SHA": before_main_sha,
            "CURRENT_REF": "refs/pull/1/merge",
        },
    )
    assert pr_res.returncode == 1
    assert "a.py" in pr_res.stderr
    assert before_main_sha[:12] in pr_res.stderr

    _git(seed, "push", "--force", "origin", "pr-branch:main")

    force_clone = tmp_path / "force-clone"
    _git(tmp_path, "clone", "--depth=1", "--branch", "main", origin.as_uri(), str(force_clone))
    force_res = run_ci_step(
        force_clone,
        {
            "EVENT_NAME": "push",
            "PUSH_BEFORE_SHA": before_main_sha,
        },
    )
    assert force_res.returncode == 1
    assert "a.py" in force_res.stderr
    assert before_main_sha[:12] in force_res.stderr

    missing_res = run_ci_step(
        force_clone,
        {
            "EVENT_NAME": "push",
            "PUSH_BEFORE_SHA": "deadbeef" * 5,
        },
    )
    assert missing_res.returncode != 0

    new_branch_res = run_ci_step(
        force_clone,
        {
            "EVENT_NAME": "push",
            "PUSH_BEFORE_SHA": "0" * 40,
        },
    )
    assert new_branch_res.returncode == 0

    _git(seed, "checkout", "main")
    _git(seed, "reset", "--hard", before_main_sha)
    _write(seed, "a.py", "x = 1\n")
    _write(seed, "tools/comment-baseline.json", "{}\n")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "lowered to 0")
    _git(seed, "push", "--force", "origin", "main")

    ff_clone = tmp_path / "ff-clone"
    _git(tmp_path, "clone", "--depth=1", "--branch", "main", origin.as_uri(), str(ff_clone))
    ff_res = run_ci_step(
        ff_clone,
        {
            "EVENT_NAME": "push",
            "PUSH_BEFORE_SHA": before_main_sha,
        },
    )
    assert ff_res.returncode == 0
    assert before_main_sha[:12] in ff_res.stdout

    dispatch_branch_res = run_ci_step(
        pr_clone,
        {
            "EVENT_NAME": "workflow_dispatch",
            "CURRENT_REF": "refs/heads/pr-branch",
            "DEFAULT_BRANCH": "main",
        },
    )
    assert dispatch_branch_res.returncode == 1
    assert "a.py" in dispatch_branch_res.stderr


@pytest.mark.parametrize(
    ("name", "script", "expected", "expected_stdout_substring"),
    [
        (
            "unquoted_bs_newline_before_eof",
            "cat <<EOF\nhello\\\nEOF\n# payload\nEOF\n# real comment\n",
            [(6, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_double_bs_terminates",
            "cat <<EOF\nhello\\\\\nEOF\n# real comment\n",
            [(4, "full-line", "# real comment")],
            "hello\\",
        ),
        (
            "unquoted_triple_bs_continues",
            "cat <<EOF\nhello\\\\\\\nEOF\n# payload\nEOF\n# real comment\n",
            [(6, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_chained_continuations",
            "cat <<EOF\na\\\nb\\\nEOF\n# payload\nEOF\n# real comment\n",
            [(7, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_strip_tabs_continuation",
            "cat <<-EOF\n\thello\\\n\tEOF\n\t# payload\n\tEOF\n# real comment\n",
            [(6, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_strip_tabs_split_delim_with_tab",
            "cat <<-EOF\n\tEO\\\n\tF\n\t# payload\n\tEOF\n# real comment\n",
            [(6, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_continued_delimiter_word",
            "cat <<E\\\nOF\nhello\\\nEOF\n# payload\nEOF\n# real comment\n",
            [(7, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "quoted_delimiters_ignore_body_continuation",
            "cat <<'EOF'\nhello\\\nEOF\n# after squote\n"
            'cat <<"EOF"\nhello\\\nEOF\n# after dquote\n'
            "cat <<\\EOF\nhello\\\nEOF\n# after escaped\n"
            "cat <<E'O'F\nhello\\\nEOF\n# after partial\n"
            "cat <<$'EOF'\nhello\\\nEOF\n# after ansi\n",
            [
                (4, "full-line", "# after squote"),
                (8, "full-line", "# after dquote"),
                (12, "full-line", "# after escaped"),
                (16, "full-line", "# after partial"),
                (20, "full-line", "# after ansi"),
            ],
            "hello\\",
        ),
        (
            "unquoted_expansions_and_inner_comments_not_counted",
            "cat <<EOF\n"
            "$(echo hi \\\n"
            "EOF\n"
            ")\n"
            "${x:-foo\\\n"
            "EOF\n"
            "}\n"
            "`echo bt\\\n"
            "EOF\n"
            "`\n"
            "$(\n"
            "  # don't count ( inside heredoc\n"
            "  echo ok\n"
            ")\n"
            "${x:-# not a comment}\n"
            'It\'s "quoted" and \\$(escaped\n'
            '${x:-"}"}\n'
            "${x:-a\\}b}\n"
            "$((1 << 2))\n"
            "$\\\n"
            "EOF\n"
            "# payload\n"
            "EOF\n"
            "# real comment\n",
            [(24, "full-line", "# real comment")],
            "# payload",
        ),
        (
            "unquoted_heredoc_in_cmdsubst",
            'out="$(cat <<EOF\nhello\\\nEOF\n# payload\nEOF\n)"\nprintf "%s\\n" "$out"\n# real\n',
            [(8, "full-line", "# real")],
            "# payload",
        ),
        (
            "heredoc_inside_backticks_double_and_quad_bs",
            "a=`cat <<EOF\nhello\\\\\nEOF\n# payload\nEOF\n`\n"
            "b=`cat <<EOF\nhello\\\\\\\\\nEOF\n`\n"
            "c=`cat <<'EOF'\nhello\\\nEOF\n# quoted payload\nEOF\n`\n"
            "d=`cat <<EOF\nhello\\\\\\\n\nEOF\n# triple empty payload\nEOF\n`\n"
            'printf \'%s\\n%s\\n%s\\n\' "$a" "$c" "$d"\n'
            "# real after backticks\n",
            [(25, "full-line", "# real after backticks")],
            "# triple empty payload",
        ),
        (
            "unquoted_heredoc_multiline_arith_and_nested_quoted_heredoc",
            "cat <<EOF\n"
            "$((\n"
            "  1 << 2\n"
            "))\n"
            "$(\n"
            "  cat <<'INNER'\n"
            "hello\\\n"
            "INNER\n"
            "# inside_inner\n"
            "INNER\n"
            ")\n"
            "# payload\n"
            "EOF\n"
            "# real\n",
            [(14, "full-line", "# real")],
            "# payload",
        ),
        (
            "two_heredocs_mixed_unquoted_and_quoted",
            "cat <<A <<'B'\nx\\\nA\n# in A\nA\ny\\\nB\n# real after B\n",
            [(8, "full-line", "# real after B")],
            "y\\",
        ),
    ],
)
def test_unquoted_heredoc_continuations_and_expansions(
    tmp_path: Path,
    name: str,
    script: str,
    expected: list[tuple[int, str, str]],
    expected_stdout_substring: str,
) -> None:
    bash = shutil.which("bash")
    if bash is not None:
        executed = subprocess.run(  # noqa: S603
            [bash], input=script, capture_output=True, text=True, check=False
        )
        assert executed.returncode == 0, f"{name} failed bash: {executed.stderr}"
        assert expected_stdout_substring in executed.stdout
    _write(tmp_path, f"{name}.sh", script)
    summary = cc.scan_repository(tmp_path)
    assert [(c.line, c.kind, c.text) for c in summary.comments] == expected


def test_unquoted_heredoc_multiline_cmdsubst_with_delim_line(tmp_path: Path) -> None:
    script = (
        "cat <<EOF\n"
        "$(echo 'hi\n"
        "EOF\n"
        "')\n"
        "$(cat <<INNER\n"
        "hello\n"
        "EOF\n"
        "INNER\n"
        ")\n"
        "# payload\n"
        "EOF\n"
        "# real comment\n"
    )
    dash = shutil.which("dash")
    if dash is not None:
        executed = subprocess.run(  # noqa: S603
            [dash], input=script, capture_output=True, text=True, check=False
        )
        assert executed.returncode == 0, executed.stderr
        assert "# payload" in executed.stdout
    _write(tmp_path, "posix_expansion.sh", script)
    summary = cc.scan_repository(tmp_path)
    assert [(c.line, c.kind, c.text) for c in summary.comments] == [
        (12, "full-line", "# real comment")
    ]


def test_unquoted_heredoc_param_squote_and_split_delim(tmp_path: Path) -> None:
    zsh_param = "cat <<EOF\n${x:-it's}\nEOF\n# real\n"
    _write(tmp_path, "zsh_param.sh", zsh_param)
    split_delim = "cat <<EOF\nEO\\\nF\n# after split\n"
    _write(tmp_path, "split_delim.sh", split_delim)
    crlf_heredoc = b"cat <<EOF\r\nhello\\\r\nEOF\r\n# after crlf\r\n"
    (tmp_path / "crlf_heredoc.sh").write_bytes(crlf_heredoc)

    summary = cc.scan_repository(tmp_path)
    by_file = {
        path: [(c.line, c.kind, c.text) for c in summary.comments if c.path == path]
        for path in ("zsh_param.sh", "split_delim.sh", "crlf_heredoc.sh")
    }
    assert by_file["zsh_param.sh"] == [(4, "full-line", "# real")]
    assert by_file["split_delim.sh"] == [(4, "full-line", "# after split")]
    assert by_file["crlf_heredoc.sh"] == [(4, "full-line", "# after crlf")]


def test_should_skip_path_preserves_leading_dot_directories() -> None:
    assert cc.should_skip_path(".cache/first.py") is True
    assert cc.should_skip_path("./.cache/first.py") is True
    assert cc.should_skip_path(".run/foo.py") is True
    assert cc.should_skip_path(".turbo/foo.py") is True
    assert cc.should_skip_path("./contracts/foo.py") is True
    assert cc.should_skip_path("././benchmarks/foo.py") is True
    assert (
        cc.should_skip_path("hub/backend/src/trading_max/synthesis/_pi/node_modules/a.js") is True
    )
    assert cc.should_skip_path(".contracts/foo.py") is False
    assert cc.should_skip_path(".benchmarks/foo.py") is False
    assert cc.should_skip_path(".build/foo.py") is False


def test_base_ref_allows_pure_rename_and_rename_with_edits_and_blocks_increases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_git_repo(tmp_path)
    original_body = (
        "# c1\n"
        "# c2\n"
        "def compute(alpha: int, beta: int) -> int:\n"
        "    total = alpha + beta\n"
        "    scaled = total * 2\n"
        "    adjusted = scaled + 10\n"
        "    return adjusted\n"
    )
    _write(tmp_path, "backend/src/mod.py", original_body)
    _write(tmp_path, "backend/src/other.py", "# existing\nVALUE = 1\n")
    _write(
        tmp_path,
        "backend/src/clean.py",
        "def helper(x: int) -> int:\n    y = x + 1\n    z = y * 3\n    return z\n",
    )
    baseline = tmp_path / "tools" / "comment-baseline.json"
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base with baseline")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    capsys.readouterr()

    _git(tmp_path, "checkout", "-b", "pure-rename")
    (tmp_path / "hub" / "backend" / "src").mkdir(parents=True, exist_ok=True)
    _git(tmp_path, "mv", "backend/src/mod.py", "hub/backend/src/mod.py")
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--update-baseline",
                "--base-ref",
                base_sha,
            ]
        )
        == 0
    )
    assert json.loads(baseline.read_text(encoding="utf-8")) == {
        "backend/src/other.py": 1,
        "hub/backend/src/mod.py": 2,
    }
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "pure rename")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 0
    capsys.readouterr()

    edited_same_comments = (
        "# c1\n"
        "# c2\n"
        "def compute(alpha: int, beta: int) -> int:\n"
        "    total = alpha + beta\n"
        "    scaled = total * 2\n"
        "    adjusted = scaled + 20\n"
        "    return adjusted\n"
    )
    _write(tmp_path, "hub/backend/src/mod.py", edited_same_comments)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "rename plus content modification")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 0
    capsys.readouterr()

    edited_fewer_comments = (
        "# c1\n"
        "def compute(alpha: int, beta: int) -> int:\n"
        "    total = alpha + beta\n"
        "    scaled = total * 2\n"
        "    adjusted = scaled + 20\n"
        "    return adjusted\n"
    )
    _write(tmp_path, "hub/backend/src/mod.py", edited_fewer_comments)
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 1
    assert "Stale comment baseline for hub/backend/src/mod.py" in capsys.readouterr().err
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--update-baseline",
                "--base-ref",
                base_sha,
            ]
        )
        == 0
    )
    assert json.loads(baseline.read_text(encoding="utf-8")) == {
        "backend/src/other.py": 1,
        "hub/backend/src/mod.py": 1,
    }
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 0
    capsys.readouterr()

    increased_comments = (
        "# c1\n"
        "# c2\n"
        "# c3\n"
        "def compute(alpha: int, beta: int) -> int:\n"
        "    total = alpha + beta\n"
        "    scaled = total * 2\n"
        "    adjusted = scaled + 20\n"
        "    return adjusted\n"
    )
    _write(tmp_path, "hub/backend/src/mod.py", increased_comments)
    assert (
        cc.main(
            [
                "--root",
                str(tmp_path),
                "--baseline",
                str(baseline),
                "--update-baseline",
                "--base-ref",
                base_sha,
            ]
        )
        == 1
    )
    assert "hub/backend/src/mod.py" in capsys.readouterr().err

    baseline.write_text(
        json.dumps({"backend/src/other.py": 1, "hub/backend/src/mod.py": 3}, indent=2) + "\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "rename with increased comments and forged baseline")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 1
    err = capsys.readouterr().err
    assert "increased from 2 to 3" in err
    assert "hub/backend/src/mod.py" in err


def test_base_ref_rename_preserves_security_against_copy_overwrite_and_unrelated_edits(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _init_git_repo(tmp_path)
    body_a = (
        "# only one\n"
        "def alpha_fn(x: int) -> int:\n"
        "    step1 = x + 10\n"
        "    step2 = step1 * 2\n"
        "    return step2\n"
    )
    body_b = (
        "# b1\n"
        "# b2\n"
        "# b3\n"
        "def beta_fn(y: int) -> int:\n"
        "    step1 = y + 20\n"
        "    step2 = step1 * 5\n"
        "    return step2\n"
    )
    clean_body = (
        "def clean_fn(z: int) -> int:\n"
        "    step1 = z + 30\n"
        "    step2 = step1 * 7\n"
        "    return step2\n"
    )
    _write(tmp_path, "a.py", body_a)
    _write(tmp_path, "b.py", body_b)
    _write(tmp_path, "clean.py", clean_body)
    baseline = tmp_path / "tools" / "comment-baseline.json"
    assert cc.main(["--root", str(tmp_path), "--baseline", str(baseline), "--init-baseline"]) == 0
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "initial")
    base_sha = _git(tmp_path, "rev-parse", "HEAD")
    capsys.readouterr()

    _git(tmp_path, "checkout", "-b", "copy-not-rename", base_sha)
    _write(tmp_path, "a_copy.py", body_a)
    baseline.write_text(
        json.dumps({"a.py": 1, "a_copy.py": 1, "b.py": 3}, indent=2) + "\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "copy instead of rename")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 1
    assert "a_copy.py" in capsys.readouterr().err

    _git(tmp_path, "checkout", "-b", "rename-clean-and-add-comment", base_sha)
    _git(tmp_path, "mv", "clean.py", "moved_clean.py")
    _write(tmp_path, "moved_clean.py", "# added after rename\n" + clean_body)
    baseline.write_text(
        json.dumps({"a.py": 1, "b.py": 3, "moved_clean.py": 1}, indent=2) + "\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "rename clean file and add comment")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 1
    assert "moved_clean.py" in capsys.readouterr().err

    _git(tmp_path, "checkout", "-b", "rename-plus-unrelated-inflation", base_sha)
    _git(tmp_path, "mv", "a.py", "moved_a.py")
    _write(tmp_path, "b.py", "# extra\n" + body_b)
    baseline.write_text(
        json.dumps({"b.py": 4, "moved_a.py": 1}, indent=2) + "\n",
        encoding="utf-8",
    )
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "valid rename with unrelated baseline bump")
    assert cc.main(["--root", str(tmp_path), "--base-ref", base_sha]) == 1
    err = capsys.readouterr().err
    assert "b.py" in err
    assert "moved_a.py" not in err


def test_remap_baseline_for_renames_handles_swap_chain_and_overwrite() -> None:
    assert cc.remap_baseline_for_renames(
        {"a.py": 1, "b.py": 3},
        {"a.py": "b.py", "b.py": "a.py"},
    ) == {"a.py": 3, "b.py": 1}
    assert cc.remap_baseline_for_renames(
        {"a.py": 1, "b.py": 3},
        {"a.py": "b.py", "b.py": "c.py"},
    ) == {"b.py": 1, "c.py": 3}
    assert cc.remap_baseline_for_renames(
        {"a.py": 1, "b.py": 3},
        {"a.py": "b.py"},
    ) == {"b.py": 1}
    assert (
        cc.remap_baseline_for_renames(
            {"b.py": 3},
            {"clean.py": "b.py"},
        )
        == {}
    )


def test_base_ref_rename_works_in_shallow_clone(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    _git(origin, "config", "uploadpack.allowAnySHA1InWant", "true")

    seed = tmp_path / "seed"
    _init_git_repo(seed)
    _git(seed, "remote", "add", "origin", origin.as_uri())
    _write(seed, "backend/src/mod.py", "# legacy\nVALUE = 1\n")
    _write(seed, "tools/comment-baseline.json", '{\n  "backend/src/mod.py": 1\n}\n')
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "base")
    base_sha = _git(seed, "rev-parse", "HEAD")
    _git(seed, "push", "-u", "origin", "main")

    _git(seed, "checkout", "-b", "move-branch")
    (seed / "hub" / "backend" / "src").mkdir(parents=True, exist_ok=True)
    _git(seed, "mv", "backend/src/mod.py", "hub/backend/src/mod.py")
    _write(seed, "tools/comment-baseline.json", '{\n  "hub/backend/src/mod.py": 1\n}\n')
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "move mod")
    _git(seed, "push", "origin", "move-branch")

    shallow = tmp_path / "shallow"
    _git(tmp_path, "clone", "--depth=1", "--branch", "move-branch", origin.as_uri(), str(shallow))
    _git(shallow, "fetch", "--no-tags", "--depth=1", "origin", base_sha)

    assert cc.main(["--root", str(shallow), "--base-ref", base_sha]) == 0
    assert base_sha[:12] in capsys.readouterr().out
