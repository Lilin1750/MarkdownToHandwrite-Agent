"""Convert a Word answer document into the Markdown dialect two_column.py expects.

The docx in the wild is plain text with per-run fonts: a handwriting font for prose
and a monospace font for code. Nothing here tries to be a general converter — it
keeps prose paragraphs, fenced code runs, headings, and lifts simple `x^y`
superscripts into LaTeX so the handwriting engine can typeset them.
"""

from __future__ import annotations

import argparse
import re
from pathlib import Path

from docx import Document
from docx.shared import Pt

MONO_FONTS = {"consolas", "courier new", "courier", "dejavu sans mono", "menlo", "monaco"}
SUPERSCRIPT = re.compile(r"(?P<base>[A-Za-z0-9)\]])\^(?P<exp>\{[^}]{1,12}\}|[A-Za-z0-9]+)")


def _font_names(paragraph) -> set[str]:
    names: set[str] = set()
    for run in paragraph.runs:
        if not run.text.strip():
            continue
        name = run.font.name
        if name:
            names.add(name.lower())
        style_font = run.style.font.name if run.style is not None else None
        if style_font:
            names.add(style_font.lower())
    return names


def _is_code(paragraph) -> bool:
    names = _font_names(paragraph)
    return bool(names) and names <= MONO_FONTS


def _lift_superscripts(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        exp = match.group("exp").strip("{}")
        return f"${match.group('base')}^{{{exp}}}$"

    return SUPERSCRIPT.sub(replace, text)


def _clean(text: str) -> str:
    text = text.replace("\u00a0", " ").replace("\u3000", " ")
    return re.sub(r"[ \t]+", " ", text).strip()


def convert(path: Path) -> str:
    document = Document(str(path))
    lines: list[str] = []
    code: list[str] = []

    def flush_code() -> None:
        nonlocal code
        if code:
            lines.append("```")
            lines.extend(code)
            lines.append("```")
            lines.append("")
            code = []

    for paragraph in document.paragraphs:
        text = _clean(paragraph.text)
        if _is_code(paragraph):
            code.append(paragraph.text.rstrip())
            continue
        flush_code()
        if not text:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        style = (paragraph.style.name or "").lower() if paragraph.style is not None else ""
        if style.startswith("heading"):
            level = "".join(ch for ch in style if ch.isdigit()) or "2"
            lines.append(f"{'#' * min(int(level), 6)} {text}")
            lines.append("")
            continue
        lines.extend([_lift_superscripts(text), ""])
    flush_code()
    return "\n".join(lines).strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert a docx answer document to answer Markdown.")
    parser.add_argument("input", help="Input .docx file.")
    parser.add_argument("-o", "--output", required=True, help="Output .md path.")
    args = parser.parse_args(argv)
    markdown = convert(Path(args.input))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(markdown, encoding="utf-8")
    code_lines = sum(1 for line in markdown.splitlines() if line.startswith("```"))
    print(f"Wrote {output}: {len(markdown.splitlines())} lines, {code_lines // 2} code block(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
