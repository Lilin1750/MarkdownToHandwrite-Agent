"""Render Markdown handwriting to transparent-background PNG pages.

The upstream tool only emits PDF with an opaque painted page. A PDF page has no
alpha channel, so transparency has to come from the RGBA page images the
renderer already builds in memory: draw on an empty RGBA canvas instead of the
paper fill, then save the pages as PNG.
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageDraw

from markdown_to_handwrite.config import color, load_config, mm_to_px, validate_layout_options
from markdown_to_handwrite.markdown_parser import parse_markdown
from markdown_to_handwrite.renderer import ReportRenderer


class TransparentRenderer(ReportRenderer):
    """ReportRenderer that paints no paper and keeps the alpha channel."""

    rules: str = "none"
    margin_line: bool = False

    def __init__(self, config, base_dir: str | Path = ".", rules: str = "none", margin_line: bool = False):
        self.rules = rules
        self.margin_line = margin_line
        super().__init__(config, base_dir)

    def _make_background(self) -> Image.Image:
        page = Image.new("RGBA", (self.page_w, self.page_h), (0, 0, 0, 0))
        if self.rules == "none" and not self.margin_line:
            return page
        draw = ImageDraw.Draw(page)
        bg = self.config.background
        line_color = color(bg.line_color, 160)
        gap_x = self.margin_left // 2
        gap_y = self.margin_top // 2
        right = self.page_w - self.margin_right // 2
        bottom = self.page_h - self.margin_bottom // 2
        if self.rules == "lined":
            gap = mm_to_px(bg.line_gap_mm, self.dpi)
            for y in range(self.margin_top, self.page_h - self.margin_bottom + 1, gap):
                draw.line((gap_x, y, right, y), fill=line_color, width=1)
        elif self.rules == "grid":
            gap = mm_to_px(bg.grid_size_mm, self.dpi)
            for x in range(gap_x, right + 1, gap):
                draw.line((x, gap_y, x, bottom), fill=line_color, width=1)
            for y in range(gap_y, bottom + 1, gap):
                draw.line((gap_x, y, right, y), fill=line_color, width=1)
        elif self.rules == "dot":
            gap = mm_to_px(bg.dot_gap_mm, self.dpi)
            radius = max(1, bg.dot_radius_px)
            for x in range(gap_x, right + 1, gap):
                for y in range(gap_y, bottom + 1, gap):
                    draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=line_color)
        if self.margin_line:
            x = self.margin_left - mm_to_px(3.0, self.dpi)
            draw.line((x, gap_y, x, bottom), fill=color(bg.margin_line_color, 150), width=2)
        return page


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate handwritten pages as transparent-background PNG images."
    )
    parser.add_argument("input", help="Input Markdown file.")
    parser.add_argument("-o", "--output", default="output/png/page.png", help="Output PNG path (pages 2+ get -2, -3 suffixes).")
    parser.add_argument("-c", "--config", help="Optional JSON config file.")
    parser.add_argument("--rules", choices=["none", "lined", "grid", "dot"], default="none", help="Draw helper lines (ink-less, transparent paper).")
    parser.add_argument("--margin-line", action="store_true", help="Draw the left margin rule.")
    parser.add_argument("--font", help="Override handwriting font path.")
    parser.add_argument("--ink-color", help="Override ink color, e.g. #17233b.")
    parser.add_argument("--seed", help="Override random seed.")
    parser.add_argument("--dpi", type=int, help="Override render DPI.")
    parser.add_argument("--char-spacing", type=float, help="Character advance adjustment in output pixels (-12 to 24).")
    parser.add_argument("--spacing-jitter", type=float, help="Character advance jitter sigma as a font-size ratio (0 to 0.1).")
    justification = parser.add_mutually_exclusive_group()
    justification.add_argument("--justify", dest="justify", action="store_true")
    justification.add_argument("--no-justify", dest="justify", action="store_false")
    justification.set_defaults(justify=None)
    parser.add_argument("--trim", action="store_true", help="Crop each page to the ink bounding box.")
    return parser


def _output_paths(target: Path, count: int) -> list[Path]:
    if target.suffix.lower() != ".png":
        target = target / "page.png" if not target.exists() or target.is_dir() else target.with_suffix(".png")
    stem, parent = target.stem, target.parent
    return [parent / f"{stem}.png"] + [parent / f"{stem}-{index}.png" for index in range(2, count + 1)]


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    input_path = Path(args.input)
    config = load_config(args.config)
    config.background.style = "plain"
    config.background.image = None
    config.background.auto_discover = False
    if args.font:
        config.handwriting.font_path = args.font
    if args.ink_color:
        config.handwriting.ink_color = args.ink_color
    if args.seed is not None:
        config.handwriting.seed = args.seed
    if args.dpi:
        config.page.dpi = args.dpi
    if args.char_spacing is not None:
        config.handwriting.word_spacing_px = args.char_spacing
    if args.spacing_jitter is not None:
        config.handwriting.advance_jitter_sigma_ratio = args.spacing_jitter
    if args.justify is not None:
        config.layout.justify_paragraphs = args.justify
    validate_layout_options(config)

    blocks = parse_markdown(input_path.read_text(encoding="utf-8"))
    renderer = TransparentRenderer(config, base_dir=input_path.parent, rules=args.rules, margin_line=args.margin_line)
    pages = renderer.render(blocks)
    paths = _output_paths(Path(args.output), len(pages))
    for page, path in zip(pages, paths):
        path.parent.mkdir(parents=True, exist_ok=True)
        image = page
        if args.trim:
            box = page.getchannel("A").getbbox()
            if box:
                image = page.crop(box)
        image.save(path, "PNG", dpi=(config.page.dpi, config.page.dpi))
    print("\n".join(str(path) for path in paths))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
