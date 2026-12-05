"""Render Markdown into the physical rectangles of a confirmed overlay layout."""

from __future__ import annotations

import argparse
import hashlib
import math
import sys
from collections import defaultdict
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, NoReturn

from PIL import Image

from .config import ReportConfig, color, config_from_dict, load_config, mm_to_px, pt_to_px
from .markdown_parser import Block, HeadingBlock, ImageBlock, InlinePart, PageBreakBlock, ParagraphBlock, parse_markdown
from .math_renderer import LatexRenderError
from .overlay import MANIFEST, initialize, read_object, rect_mm, replace_image
from .region_layout import load_layout, measure, number, preview, scan, write_json
from .renderer import ReportRenderer

CORRECTION_COLOR = "#C62828"


class _RegionRenderer(ReportRenderer):
    def _make_background(self) -> Image.Image:
        return Image.new("RGBA", (self.page_w, self.page_h))

    def _new_page(self) -> None:
        if self.pages:
            raise ValueError(f"content does not fit the available height ({self.bottom_limit - self.margin_top} px)")
        super()._new_page()

    def _ensure_space(self, height: int) -> None:
        extra = self.y + height - self.bottom_limit
        if extra > 0:
            raise ValueError(f"content needs at least {extra * 25.4 / self.dpi:.1f} mm more height")

    def _report_formula_error(self, latex: str, error: LatexRenderError) -> NoReturn:
        raise ValueError(f"unsupported formula {latex!r}: {error}") from error

    def _render_formula_image(self, text: str, seed_extra: str) -> Image.Image:
        try:
            return self.formula_renderer.render(text, pt_to_px(self.config.handwriting.math_font_pt, self.dpi),
                                                self.content_w, seed_extra)
        except LatexRenderError as error:
            self._report_formula_error(text, error)
            raise

    def _layout_rich_parts(self, parts, size, max_width, normal_line_h, seed_extra, first_line_width=None):
        return super()._layout_rich_parts(parts, size, max_width, max(normal_line_h, self.minimum_line_height),
                                         seed_extra, first_line_width=first_line_width)


def _text(parts: list[InlinePart]) -> str:
    return "".join(part.text if part.kind != "hardbreak" else "\n" for part in parts).strip()


def _correction_marker(block: Block) -> bool:
    return isinstance(block, ParagraphBlock) and not any(part.kind == "math" for part in block.parts) and (
        _text(block.parts).rstrip(":：。 ") in {"订正", "更正", "改正", "纠错", "修正"}
    )


def _questions(blocks: list[Block]) -> dict[str, tuple[HeadingBlock, list[Block]]]:
    questions: dict[str, tuple[HeadingBlock, list[Block]]] = {}
    current: list[Block] | None = None
    for block in blocks:
        if isinstance(block, HeadingBlock):
            key = _text(block.parts)
            if not key or key in questions:
                raise ValueError(f"empty or duplicate Markdown heading: {key!r}")
            current = []
            questions[key] = block, current
        elif current is not None:
            current.append(block)
        else:
            raise ValueError("expected a Markdown question heading before the first answer block")
    if not questions:
        raise ValueError("no Markdown question headings found")
    return questions


def _assign(blocks: list[Block], regions: list[dict[str, Any]]) -> list[tuple[list[Block], bool]]:
    questions = _questions(blocks)
    used: dict[str, list[tuple[int, int]]] = defaultdict(list)
    tasks = []
    for region in regions:
        name, question = region["id"], region.get("question")
        if not isinstance(question, str) or question not in questions:
            raise ValueError(f"{name}: no matching Markdown heading for question {question!r}")
        heading, answer = questions[question]
        limits = region.get("blocks", [1, len(answer)])
        if not isinstance(limits, list) or len(limits) != 2 or any(type(i) is not int for i in limits):
            raise ValueError(f"{name}: blocks must be a [first, last] inclusive integer range")
        start, stop = limits
        if not 1 <= start <= stop <= len(answer):
            raise ValueError(f"{name}: blocks must be within 1..{len(answer)} for {question}")
        used[question].append((start, stop))
        selected = answer[start - 1:stop]
        if region.get("include_heading"):
            selected.insert(0, heading)
        tasks.append((selected, any(_correction_marker(block) for block in answer[:start - 1])))
    for key, (_, answer) in questions.items():
        end = 0
        for start, stop in sorted(used[key]):
            if start != end + 1:
                raise ValueError(f"question {key}: block ranges overlap or leave gaps at block {end + 1}")
            end = stop
        if end != len(answer) or not end:
            raise ValueError(f"question {key}: answer blocks are missing or not assigned to a region")
    return tasks


def _render(blocks: list[Block], region: dict[str, Any], config: ReportConfig, target: Path,
            already_correcting: bool = False) -> dict[str, Any]:
    name = region["id"]
    x0, y0, x1, y1 = region["rect_mm"]
    rect_mm(region["rect_mm"], name)
    dpi = config.page.dpi
    if type(dpi) is not int:
        raise ValueError(f"{name}: render dpi must be an integer")
    number(dpi, 36, 1200, f"{name} dpi")
    width, height = (math.floor(d * dpi / 25.4 + 1e-7) for d in (x1 - x0, y1 - y0))
    pad = number(region.get("padding_mm", 2), 0, min(x1 - x0, y1 - y0) / 2, f"{name} padding_mm")
    pitch = (number(region["line_pitch_mm"], 0.5, y1 - y0, f"{name} line_pitch_mm")
             if "line_pitch_mm" in region else 0)
    if min(width, height) - 2 * mm_to_px(pad, dpi) < 8 or width * height > 40_000_000:
        raise ValueError(f"{name}: region is too small after padding or exceeds 40 million pixels")
    if not blocks:
        raise ValueError(f"{name}: no answer blocks to render")
    if any(isinstance(block, (ImageBlock, PageBreakBlock)) for block in blocks):
        raise ValueError(f"{name}: embedded images and explicit page breaks are not supported inside a region")
    if config.handwriting.seed is not None and type(config.handwriting.seed) is not int:
        raise ValueError(f"{name}: render seed must be an integer or null")
    config.page.width_mm, config.page.height_mm = width * 25.4 / dpi, height * 25.4 / dpi
    config.page.margin_top_mm = config.page.margin_left_mm = pad
    config.page.margin_bottom_mm = config.page.margin_right_mm = pad
    config.background.style = "plain"
    config.background.image = None
    config.background.auto_discover = False
    config.layout.show_page_numbers = config.layout.number_sections = config.layout.justify_paragraphs = False
    original = config.handwriting.ink_color
    renderer = _RegionRenderer(config)
    renderer.minimum_line_height = mm_to_px(pitch, dpi)
    correcting = already_correcting
    try:
        for block in blocks:
            new_color = CORRECTION_COLOR if correcting or _correction_marker(block) else original
            if new_color != config.handwriting.ink_color:
                config.handwriting.ink_color = new_color
                renderer.engine.ink = color(new_color, 255)
            correcting = correcting or _correction_marker(block)
            renderer.render([block])
    except ValueError as exc:
        raise ValueError(f"{name} (page {region['page']}): {exc}") from exc
    finally:
        config.handwriting.ink_color = original
    image = renderer.page
    alpha = image.getchannel("A")
    box = alpha.getbbox()
    if not box:
        raise ValueError(f"{name}: no ink was produced")
    if box[0] == 0 or box[1] == 0 or box[2] >= image.width or box[3] >= image.height:
        raise ValueError(f"{name}: ink touches the image boundary; add padding or enlarge the region")
    image.crop((0, 0, box[2] + 1, box[3] + 1)).save(target, "PNG", dpi=(dpi, dpi))
    return {"config": asdict(config), "padding_mm": pad, "line_pitch_mm": pitch,
            "starts_in_correction": already_correcting}


def render_job(background: Path, layout_path: Path, answers: Path, workspace: Path,
               config_path: Path | None, approve: bool) -> Path:
    if workspace.exists():
        raise FileExistsError(f"workspace already exists: {workspace}")
    layout = load_layout(background, layout_path, approved=approve)
    source = answers.read_bytes()
    tasks = _assign(parse_markdown(source.decode("utf-8-sig")), layout["regions"])
    with TemporaryDirectory(prefix="handwriting-regions-") as temp:
        staging = Path(temp)
        (staging / "images").mkdir()
        for index, (region, (blocks, correcting)) in enumerate(zip(layout["regions"], tasks), 1):
            config = load_config(config_path)
            if "dpi" in region:
                config.page.dpi = region["dpi"]
            if "seed" in region:
                config.handwriting.seed = region["seed"]
            region["png"] = f"images/IMG-{index:03d}-r01.png"
            region["render"] = _render(blocks, region, config, staging / region["png"], correcting)
            region["dpi"] = config.page.dpi
            region["seed"] = config.handwriting.seed
        spec = staging / "layout_spec.json"
        write_json(spec, layout)
        source_path = staging / "answers.md"
        source_path.write_bytes(source)
        return initialize(background, spec, workspace, source_path)


def rerender(workspace: Path, name: str, fragment: Path, config_path: Path | None) -> Path:
    manifest = read_object(workspace / MANIFEST)
    item = next((item for item in manifest["images"] if item["id"] == name), None)
    if item is None:
        raise ValueError(f"unknown image ID: {name}")
    last = item["versions"][-1]
    old = last["render"]
    if config_path is not None:
        config = load_config(config_path)
    else:
        config = config_from_dict(old["config"]) if "config" in old else ReportConfig()
        dpi = last["dpi"]
        if not float(dpi).is_integer():
            raise ValueError(f"{name}: use --config with an integral rendering DPI for the new PNG")
        config.page.dpi = int(dpi)
        config.handwriting.seed = last["seed"]
    region = dict(item)
    if "padding_mm" in old:
        region["padding_mm"] = old["padding_mm"]
    if old.get("line_pitch_mm"):
        region["line_pitch_mm"] = old["line_pitch_mm"]
    source = fragment.read_bytes()
    with TemporaryDirectory(prefix="handwriting-revision-") as temp:
        target = Path(temp) / f"{name}.png"
        blocks = parse_markdown(source.decode("utf-8-sig"))
        settings = _render(blocks, region, config, target, old.get("starts_in_correction", False))
        settings["fragment_sha256"] = hashlib.sha256(source).hexdigest()
        return replace_image(workspace, name, target, config.page.dpi, config.handwriting.seed, settings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    capture = commands.add_parser("scan", help="export background images for the Agent's vision model")
    capture.add_argument("background", type=Path)
    capture.add_argument("directory", type=Path)
    capture.add_argument("--dpi", type=int, default=120)
    capture.add_argument("--pages", type=int, nargs="+")
    locate = commands.add_parser("measure", help="calibrate vision observations and create numbered previews")
    locate.add_argument("background", type=Path)
    locate.add_argument("observations", type=Path)
    locate.add_argument("directory", type=Path)
    locate.add_argument("--radius-mm", type=float, default=3.0)
    review = commands.add_parser("preview", help="preview an edited or offline layout")
    review.add_argument("background", type=Path)
    review.add_argument("layout", type=Path)
    review.add_argument("directory", type=Path)
    render = commands.add_parser("render", help="render one transparent PNG per region and compose the PDF")
    render.add_argument("background", type=Path)
    render.add_argument("layout", type=Path)
    render.add_argument("answers", type=Path)
    render.add_argument("workspace", type=Path)
    render.add_argument("--config", type=Path)
    render.add_argument("--approve", action="store_true", help="allow measurements flagged for review")
    change = commands.add_parser("rerender", help="replace one numbered PNG from a Markdown fragment")
    change.add_argument("workspace", type=Path)
    change.add_argument("id")
    change.add_argument("fragment", type=Path)
    change.add_argument("--config", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.action == "scan":
            output = scan(args.background, args.directory, args.dpi, args.pages)
        elif args.action == "measure":
            output = measure(args.background, args.observations, args.directory, args.radius_mm)
        elif args.action == "preview":
            spec = load_layout(args.background, args.layout, approved=True)
            args.directory.mkdir()
            preview(args.background, spec, args.directory)
            output = args.directory
        elif args.action == "render":
            output = render_job(args.background, args.layout, args.answers, args.workspace, args.config, args.approve)
        else:
            output = rerender(args.workspace, args.id, args.fragment, args.config)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        print(f"regions: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
