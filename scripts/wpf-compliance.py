#!/usr/bin/env python3
"""
wpf-compliance.py - machine checks for the two WPF standards.

Implements the checks named in docs/standards/wpf-design-system-standard.md and
docs/standards/wpf-powershell-gui-standard.md that can run on a Linux runner. Anything that
needs a Windows WPF host (XamlReader.Load) or human judgement stays review-only in those docs.

Checks (id: rule):
  ascii            design 1, gui 4  : no byte above 127 in a .ps1 / .xaml (or a doc snippet)
  fonts            design 2         : FontFamily is only Segoe UI or Consolas
  setters-order    design 12        : every Style lists its Setters before any property element
  colour-literals  design 13        : a colour literal is a Reference 1 token value or sits on a
                                      resource-dictionary line (applies to files that use Hub.*)
  interpolation    gui 5            : "$var:" in a double-quoted string needs ${var}
  tool-ini         gui 12           : tool.ini has the required keys and Version matches the script
  ps51-syntax      gui 4            : PSScriptAnalyzer PSUseCompatibleSyntax with target 5.1, plus a
                                      zero-parser-error check, run under pwsh on the Linux runner
                                      (a PowerShell 7 parser alone accepts ternary, ??, && and
                                      other syntax Windows PowerShell 5.1 rejects)

Targets:
  --root DIR   scan every .ps1, .xaml and tool.ini under DIR (default: the repo root)
  --docs       also scan the fenced ```xml and ```powershell snippets in the two WPF standards,
               which are the reference templates tools copy from (default on when run in Apollo)

Usage:
  python3 scripts/wpf-compliance.py                    # Apollo CI: files plus doc snippets
  python3 scripts/wpf-compliance.py --root path/to/tools --no-docs
  python3 scripts/wpf-compliance.py --require-analyzer # fail when pwsh/PSScriptAnalyzer is absent
  python3 scripts/wpf-compliance.py --emit-tokens > wpf-tokens.txt   # token list for tool repos
  python3 scripts/wpf-compliance.py --root . --no-docs --tokens-file scripts/wpf-tokens.txt \\
      --require-analyzer                               # a tool repo's vendored copy

Exit 0 clean, 1 on any finding (or a missing analyzer with --require-analyzer).
Stdlib only; the ps51-syntax check shells out to pwsh.
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DESIGN_DOC = ROOT / "docs" / "standards" / "wpf-design-system-standard.md"
GUI_DOC = ROOT / "docs" / "standards" / "wpf-powershell-gui-standard.md"
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "vendor", "dist", "build"}
ANALYZER_VERSION = "1.24.0"

ALLOWED_FONTS = {"segoe ui", "consolas"}
TOOL_INI_FILETYPES = {"PS1GUI", "PS1", "EXE", "BAT", "URL", "Path"}
TOOL_INI_REQUIRED = {
    "Data": ("FileName", "FileType"),
    "Description": ("Author", "Version", "!Description"),
}

WPF_NS = "http://schemas.microsoft.com/winfx/2006/xaml/presentation"
X_NS = "http://schemas.microsoft.com/winfx/2006/xaml"
FENCE = re.compile(r"^```(\w*)\s*$")
COLOUR = re.compile(r"#(?:[0-9A-Fa-f]{8}|[0-9A-Fa-f]{6}|[0-9A-Fa-f]{3,4})\b")
RESOURCE_LINE = re.compile(r"<(?:Color|SolidColorBrush|GradientStop)\b[^>]*x:Key=|<Color\b")
# "$name:" where the colon is NOT followed by a name character: the parser reads `$name:` as a
# scope or drive qualifier and fails ("':' was not followed by a valid variable name
# character"). `$env:PATH`, `$script:Log` and `$x::Member` are valid and not matched.
INTERP = re.compile(r'"[^"\n]*\$[A-Za-z_]\w*:(?![\w{$:(])[^"\n]*"')
SHADOW = re.compile(r"DropShadowEffect\b[^>]*Color=")
# A fenced snippet is exempt from named checks when the line directly above the fence is
#   <!-- wpf-compliance: skip ps51-syntax interpolation -->
# Use it for deliberately broken demonstrations and for templates with placeholder tokens.
SKIP_MARK = re.compile(r"<!--\s*wpf-compliance:\s*skip\s+([\w\s-]+?)\s*-->")
HUB_USE = re.compile(r"Hub\.[A-Za-z]")


# --------------------------------------------------------------------------- tokens
def load_token_values(doc: Path = DESIGN_DOC) -> set[str]:
    """Every #AARRGGBB value in the Reference 1 token tables, upper-cased."""
    text = doc.read_text(encoding="utf-8")
    start = text.index("## Reference 1. Color Tokens")
    end = text.index("## Reference 2.", start)
    return {m.upper() for m in re.findall(r"#[0-9A-Fa-f]{8}\b", text[start:end])}


# --------------------------------------------------------------------------- checks
def check_ascii(text: str) -> list[tuple[int, str]]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        bad = [c for c in line if ord(c) > 127]
        if bad:
            out.append((n, f"non-ASCII character U+{ord(bad[0]):04X}"))
    return out


def check_fonts(text: str) -> list[tuple[int, str]]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        for m in re.finditer(r'FontFamily\s*(?:=|Value=)\s*"([^"]*)"', line):
            val = m.group(1)
            if val.startswith("{"):
                continue  # a resource reference, resolved by the resource block
            if val.strip().lower() not in ALLOWED_FONTS:
                out.append((n, f"FontFamily {val!r} (only Segoe UI and Consolas)"))
    return out


def check_colours(text: str, tokens: set[str]) -> list[tuple[int, str]]:
    if not HUB_USE.search(text):
        return []  # legacy-theme file: the Hub token audit does not apply
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        if RESOURCE_LINE.search(line) or SHADOW.search(line):
            continue  # resource block, or the shadow colour (the one non-token literal)
        for m in COLOUR.finditer(line):
            lit = m.group(0).upper()
            if lit not in tokens:
                out.append((n, f"colour literal {m.group(0)} is not a Reference 1 token value"))
    return out


def check_interpolation(text: str) -> list[tuple[int, str]]:
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        s = line.lstrip()
        if s.startswith("#"):
            continue
        # a here-string or single-quoted literal is not interpolated; the pattern only sees
        # double-quoted spans, and `$var::` (static member) and `${var}` are fine.
        m = INTERP.search(line.replace("`$", ""))
        if m:
            out.append((n, f'"$var:" scope ambiguity, use ${{var}}: {m.group(0)[:60]}'))
    return out


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def check_setters_order(xaml: str) -> list[tuple[int, str]]:
    """design 12: no Setter after a property element (Style.Triggers, Style.Resources, ...)."""
    wrapped = (
        f'<Root xmlns="{WPF_NS}" xmlns:x="{X_NS}" '
        'xmlns:sys="clr-namespace:System;assembly=mscorlib" '
        'xmlns:local="clr-namespace:Local">' + xaml + "</Root>"
    )
    try:
        root = ET.fromstring(wrapped)
    except ET.ParseError as exc:
        return [(0, f"XAML is not well-formed: {exc}")]
    out = []
    for style in root.iter(f"{{{WPF_NS}}}Style"):
        seen_prop_element = False
        for child in style:
            name = _local(child.tag)
            if name.startswith("Style."):
                seen_prop_element = True
            elif name == "Setter" and seen_prop_element:
                prop = child.get("Property", "?")
                out.append(
                    (
                        0,
                        f"Style {style.get(f'{{{X_NS}}}Key', '?')}: Setter {prop} after a property element",
                    )
                )
    return out


def check_tool_ini(ini_path: Path) -> list[tuple[int, str]]:
    cp = configparser.ConfigParser(inline_comment_prefixes=(";",), interpolation=None)
    cp.optionxform = str
    try:
        cp.read_string(ini_path.read_text(encoding="utf-8-sig"))
    except configparser.Error as exc:
        return [(0, f"tool.ini does not parse: {exc}")]
    out = []
    for section, keys in TOOL_INI_REQUIRED.items():
        if not cp.has_section(section):
            out.append((0, f"missing [{section}]"))
            continue
        for key in keys:
            if not cp.get(section, key, fallback="").strip():
                out.append((0, f"[{section}] {key} missing or empty"))
    if out:
        return out
    ftype = cp.get("Data", "FileType").strip()
    if ftype not in TOOL_INI_FILETYPES:
        out.append((0, f"FileType {ftype!r} not one of {sorted(TOOL_INI_FILETYPES)}"))
    fname = cp.get("Data", "FileName").strip()
    script = ini_path.parent / fname
    if ftype in ("PS1GUI", "PS1") and script.is_file():
        m = re.search(
            r"""\$ScriptVersion\s*=\s*['"]([^'"]+)['"]""", script.read_text(encoding="utf-8-sig")
        )
        ver = cp.get("Description", "Version").strip()
        if m and m.group(1) != ver:
            out.append((0, f"Version {ver} differs from {fname} $ScriptVersion {m.group(1)}"))
    elif ftype in ("PS1GUI", "PS1"):
        out.append((0, f"FileName {fname} does not exist next to tool.ini"))
    return out


# --------------------------------------------------------------------------- PS 5.1 syntax
PS_RUNNER = r"""
param([string]$ListFile, [string]$OutFile)
$ErrorActionPreference = 'Stop'
Import-Module PSScriptAnalyzer
$settings = @{ Rules = @{ PSUseCompatibleSyntax = @{ Enable = $true; TargetVersions = @('5.1') } } }
$result = @()
foreach ($f in (Get-Content -LiteralPath $ListFile)) {
    $errs = $null
    $null = [System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$errs)
    foreach ($e in $errs) {
        $result += [pscustomobject]@{ File = $f; Line = $e.Extent.StartLineNumber; Rule = 'ParseError'; Message = $e.Message }
    }
    $diag = Invoke-ScriptAnalyzer -Path $f -IncludeRule PSUseCompatibleSyntax -Settings $settings
    foreach ($d in $diag) {
        $result += [pscustomobject]@{ File = $f; Line = $d.Line; Rule = $d.RuleName; Message = $d.Message }
    }
}
ConvertTo-Json -InputObject @($result) -Depth 3 | Set-Content -LiteralPath $OutFile -Encoding UTF8
"""


def analyzer_available() -> str | None:
    """Return None when pwsh and PSScriptAnalyzer are usable, else the reason they are not."""
    pwsh = shutil.which("pwsh")
    if not pwsh:
        return "pwsh not found"
    probe = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-Command",
            "Get-Module -ListAvailable PSScriptAnalyzer | Select-Object -First 1 | ForEach-Object Version",
        ],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0 or not probe.stdout.strip():
        detail = (probe.stderr or "").strip()[:200]
        return (
            f"PSScriptAnalyzer module not found on PSModulePath "
            f"(version {ANALYZER_VERSION} expected){': ' + detail if detail else ''}"
        )
    return None


def run_ps51_syntax(files: list[Path]) -> list[dict]:
    if not files:
        return []
    with tempfile.TemporaryDirectory() as td:
        listf = Path(td, "files.txt")
        listf.write_text("\n".join(str(f) for f in files) + "\n", encoding="utf-8")
        runner = Path(td, "run.ps1")
        runner.write_text(PS_RUNNER, encoding="utf-8")
        outf = Path(td, "out.json")
        proc = subprocess.run(
            [
                "pwsh",
                "-NoProfile",
                "-File",
                str(runner),
                "-ListFile",
                str(listf),
                "-OutFile",
                str(outf),
            ],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0 or not outf.exists():
            return [
                {
                    "File": "<analyzer>",
                    "Line": 0,
                    "Rule": "AnalyzerError",
                    "Message": (proc.stderr or proc.stdout)[:400],
                }
            ]
        raw = outf.read_text(encoding="utf-8-sig").strip()
        data = json.loads(raw) if raw else []
        return data if isinstance(data, list) else [data]


# --------------------------------------------------------------------------- collection
def extract_blocks(doc: Path) -> list[tuple[str, int, str, set[str]]]:
    """(language, first body line, text, skipped check ids) for each fenced block in a doc."""
    blocks, lang, start, buf, in_fence, skips, prev = [], "", 0, [], False, set(), ""
    for n, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        m = FENCE.match(line.strip())
        if m and not in_fence:
            in_fence, lang, start, buf = True, m.group(1).lower(), n + 1, []
            sm = SKIP_MARK.search(prev)
            skips = set(sm.group(1).split()) if sm else set()
        elif line.strip() == "```" and in_fence:
            blocks.append((lang, start, "\n".join(buf), skips))
            in_fence = False
        elif in_fence:
            buf.append(line)
        if line.strip():
            prev = line
    return blocks


def walk(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for fn in filenames:
            yield Path(dirpath, fn)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--root", default=str(ROOT), help="directory to scan for .ps1/.xaml/tool.ini")
    ap.add_argument("--docs", dest="docs", action="store_true", default=None)
    ap.add_argument("--no-docs", dest="docs", action="store_false")
    ap.add_argument("--require-analyzer", action="store_true")
    ap.add_argument("--json", metavar="PATH")
    ap.add_argument(
        "--tokens-file",
        metavar="PATH",
        help="read the Reference 1 colour token values from this file (one #AARRGGBB per line) "
        "instead of the Apollo design doc; used by tool repos that vendor this script",
    )
    ap.add_argument(
        "--emit-tokens",
        action="store_true",
        help="print the token values from the design doc, one per line, and exit "
        "(the content of a vendored wpf-tokens.txt)",
    )
    args = ap.parse_args(argv)
    if args.emit_tokens:
        print("\n".join(sorted(load_token_values())))
        return 0
    root = Path(args.root).resolve()
    scan_docs = args.docs if args.docs is not None else (root == ROOT)

    if args.tokens_file:
        tokens = {
            t.strip().upper()
            for t in Path(args.tokens_file).read_text(encoding="utf-8").splitlines()
            if t.strip()
        }
    else:
        tokens = load_token_values()
    findings: list[dict] = []

    def add(check: str, where: str, line: int, msg: str) -> None:
        findings.append({"check": check, "where": where, "line": line, "message": msg})

    ps_targets: list[Path] = []
    tmpdir = tempfile.TemporaryDirectory()
    try:
        for path in walk(root):
            rel = str(path.relative_to(root))
            suffix = path.suffix.lower()
            if suffix in (".ps1", ".xaml"):
                text = path.read_bytes().decode("utf-8", errors="replace")
                if suffix == ".ps1":
                    for n, m in check_ascii(text):
                        add("ascii", rel, n, m)
                    ps_targets.append(path)
                    for n, m in check_interpolation(text):
                        add("interpolation", rel, n, m)
                    for blk in re.findall(r"@'\s*\n(<[\s\S]*?)\n'@", text):
                        _xaml_checks(blk, rel, tokens, add, ascii=False)
                else:
                    _xaml_checks(text, rel, tokens, add)
            elif path.name.lower() == "tool.ini":
                for n, m in check_tool_ini(path):
                    add("tool-ini", rel, n, m)

        if scan_docs:
            for doc in (DESIGN_DOC, GUI_DOC):
                for lang, start, body, skips in extract_blocks(doc):
                    where = f"{doc.name}"
                    if lang == "xml":
                        _xaml_checks(body, where, tokens, add, line0=start, doc=doc == DESIGN_DOC)
                    elif lang in ("powershell", "ps1"):
                        for n, m in check_ascii(body):
                            add("ascii", where, start + n - 1, m)
                        if "interpolation" not in skips:
                            for n, m in check_interpolation(body):
                                add("interpolation", where, start + n - 1, m)
                        if "ps51-syntax" not in skips:
                            f = Path(tmpdir.name, f"{doc.stem}-{start}.ps1")
                            f.write_text(body, encoding="utf-8")
                            ps_targets.append(f)

        reason = analyzer_available()
        if reason:
            if args.require_analyzer:
                add("ps51-syntax", "<analyzer>", 0, f"cannot run: {reason}")
            else:
                print(f"note: ps51-syntax skipped ({reason}); CI runs it with --require-analyzer")
        else:
            for d in run_ps51_syntax(ps_targets):
                f = d["File"]
                where = (
                    Path(f).name
                    if str(f).startswith(tmpdir.name)
                    else str(Path(f).relative_to(root))
                    if Path(f).is_relative_to(root)
                    else str(f)
                )
                line = d.get("Line") or 0
                if str(f).startswith(tmpdir.name):
                    m = re.search(r"-(\d+)\.ps1$", str(f))
                    base = int(m.group(1)) if m else 1
                    stem = Path(f).name.rsplit("-", 1)[0]
                    where = f"{stem}.md"
                    line = base + max(line, 1) - 1
                add("ps51-syntax", where, line, f"{d['Rule']}: {d['Message']}")
    finally:
        tmpdir.cleanup()

    for f in findings:
        print(f"[FAIL] {f['check']:16} {f['where']}:{f['line']} {f['message']}")
    print(f"wpf-compliance: {len(findings)} finding(s)")
    if args.json:
        Path(args.json).write_text(json.dumps(findings, indent=2), encoding="utf-8")
    return 1 if findings else 0


def _xaml_checks(text, where, tokens, add, line0=1, doc=True, ascii=True):
    if ascii:
        for n, m in check_ascii(text):
            add("ascii", where, line0 + n - 1, m)
    for n, m in check_fonts(text):
        add("fonts", where, line0 + n - 1, m)
    for n, m in check_setters_order(text):
        add("setters-order", where, line0 + n - 1 if n else line0, m)
    if doc:
        for n, m in check_colours(text, tokens):
            add("colour-literals", where, line0 + n - 1, m)


if __name__ == "__main__":
    sys.exit(main())
