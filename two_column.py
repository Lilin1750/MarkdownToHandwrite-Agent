"""Two-column handwritten answer sheet from a Markdown answer document.

Layout pipeline:
1. Split the answer document into atomic blocks (paragraph / display formula / list run).
2. Render each block on its own page whose width is exactly one column, crop the ink
   vertically (never horizontally, so indents and right edges survive).
3. Detect blocks the engine had to shrink (over-wide formulas) and re-render them at
   full paper width; those span both columns and their band is kept clear elsewhere.
4. Pack with column balancing, optional sentence-level continuation across columns,
   orphan-line retry and optional baseline snapping to the paper ruling.
"""

from __future__ import annotations

import argparse
import math
import random
import re
from dataclasses import dataclass
from pathlib import Path

import fitz
from PIL import Image, ImageDraw, ImageOps

from markdown_to_handwrite.config import ReportConfig, color, load_config, mm_to_px, pt_to_px, validate_layout_options
from markdown_to_handwrite.markdown_parser import parse_markdown
from markdown_to_handwrite.handwriting import wrap_text
from markdown_to_handwrite.math_renderer import FormulaRenderer, LatexRenderError
from markdown_to_handwrite.renderer import ReportRenderer
from markdown_to_handwrite.typography import westernize_punctuation

SENTENCE_ENDS = "。！？；"
offsets_seen: dict[int, tuple[int, int]] = {}


class ProbedFormulaRenderer(FormulaRenderer):
    """FormulaRenderer that reports how hard it had to shrink to fit."""

    shrink: float = 1.0

    def render(self, latex: str, size_px: int, max_width: int, seed_extra: str = "") -> Image.Image:
        natural = super().render(latex, size_px, max_width * 100, seed_extra)
        if natural.width <= max_width:
            return natural
        image = super().render(latex, size_px, max_width, seed_extra)
        self.shrink = min(self.shrink, image.width / natural.width)
        return image

    def render_inline(self, latex: str, size_px: int, max_width: int, seed_extra: str = ""):
        natural = super().render_inline(latex, size_px, max_width * 100, seed_extra)
        if natural.width <= max_width:
            return natural
        box = super().render_inline(latex, size_px, max_width, seed_extra)
        self.shrink = min(self.shrink, box.width / natural.width)
        return box


class FragmentRenderer(ReportRenderer):
    """Renders one block on transparent paper, no page numbers, no numbering."""

    def __init__(self, config: ReportConfig, base_dir: str | Path = "."):
        config.background.style = "plain"
        config.background.image = None
        config.background.auto_discover = False
        config.layout.show_page_numbers = False
        config.layout.number_sections = False
        config.layout.number_figures = False
        super().__init__(config, base_dir)
        self.formula_renderer = ProbedFormulaRenderer(self.engine, seed=config.handwriting.seed)

    def _make_background(self) -> Image.Image:
        return Image.new("RGBA", (self.page_w, self.page_h), (0, 0, 0, 0))

    def _render_formula_image(self, text: str, seed_extra: str) -> Image.Image:
        """Use the full column width for display math.

        The base renderer always keeps 18mm clear on the right for equation tags,
        which is wrong here: a single-column unit has no tag gutter, and that
        reservation alone pushed plenty of fitting formulas into shrink/span.
        """
        size = pt_to_px(self.config.handwriting.math_font_pt, self.dpi)
        reserve = mm_to_px(18, self.dpi) if "\\tag" in text else 0
        try:
            return self.formula_renderer.render(
                text, size, max(1, self.content_w - reserve), seed_extra=seed_extra
            )
        except LatexRenderError as error:
            self._report_formula_error(text, error)
            return self.formula_renderer.blank_display(size)

    def _draw_code(self, block) -> None:
        """Code without the ruled frame: a border box is an instant machine tell.

        Leading indentation is kept verbatim (the generic wrap would strip it, which
        collapses the block structure), and a wrapped continuation hangs one level
        deeper instead of snapping back to column zero.
        """
        size = pt_to_px(self.config.handwriting.code_font_pt, self.dpi)
        line_h = round(size * self.config.handwriting.line_spacing)
        pad = mm_to_px(2.0, self.dpi)
        avail = self.content_w - 2 * pad
        space_w = max(1, round(size * 0.5))  # monospace-ish cell for one space
        lines: list[tuple[int, str]] = []
        for raw in westernize_punctuation(block.text).splitlines() or [""]:
            body = raw.rstrip().expandtabs(4)
            if not body.strip():
                lines.append((0, ""))
                continue
            lead = body[: len(body) - len(body.lstrip())]
            lead_px = len(lead) * space_w
            wrapped = wrap_text(self.engine, body.strip(), size, max(1, avail - lead_px))
            if not wrapped:
                lines.append((0, ""))
                continue
            lines.append((lead_px, wrapped[0]))
            for extra in wrapped[1:]:
                lines.append((lead_px + 4 * space_w, extra))
        height = len(lines) * line_h + 2 * pad
        self._ensure_space(height + pad)
        self.y += pad
        for indent_px, line in lines:
            if line:
                self._paste_text(
                    line, self.margin_left + pad + indent_px, self.y, size, max(1, avail - indent_px)
                )
            self.y += line_h
        self.y += pad


@dataclass
class Fragment:
    image: Image.Image
    gap: int
    wide: bool = False
    source: str = ""
    text_only: bool = False
    kind: str = "text"   # text | formula | code
    question: int = 0    # question group index, used for gaps and x jitter

    @property
    def height(self) -> int:
        return self.image.height


@dataclass
class Sheet:
    """Everything the packer needs to know about the page geometry."""

    width: int
    height: int
    columns: int
    column_width: int
    top: int
    bottom: int
    base: Image.Image
    rule: int = 0  # ruling pitch in px, 0 disables snapping

    @property
    def available(self) -> int:
        return self.bottom - self.top


# ── source handling ──────────────────────────────────────────────────────────



# Calibrated against real handwriting variance, not the engine's conservative
# defaults: rotation 0.8-4.5 deg, character shift 1.5-8 px, stroke width 10-35 %.
PERTURB_PRESETS = {
    "low":    dict(theta_deg=0.8, shift_px=1.5, elastic=0.003, baseline=0.012, advance=0.008,
                   width_jitter=0.10, ink_density=0.06, dry_brush=0.05, stroke_var=0.0020),
    "medium": dict(theta_deg=2.2, shift_px=4.0, elastic=0.007, baseline=0.030, advance=0.018,
                   width_jitter=0.20, ink_density=0.12, dry_brush=0.12, stroke_var=0.0040),
    "high":   dict(theta_deg=4.5, shift_px=8.0, elastic=0.015, baseline=0.060, advance=0.035,
                   width_jitter=0.35, ink_density=0.22, dry_brush=0.25, stroke_var=0.0070),
}


def apply_perturbation_presets(config: ReportConfig, glyph: str, ink: str, size_px: int, args=None) -> dict[str, float]:
    """Scale the two layers the reader actually perceives.

    Glyph: per-character rotation, per-character shift, elastic warp, baseline wave,
    and character advance jitter. Ink: stroke width, pressure variation, ink density,
    dry brush. Explicit CLI numbers win over the preset level.
    """
    glyph_values = PERTURB_PRESETS[glyph]
    ink_values = PERTURB_PRESETS[ink]
    hw = config.handwriting
    theta_deg = getattr(args, "theta_deg", None) or glyph_values["theta_deg"]
    shift_px = glyph_values["shift_px"]
    shift_x = getattr(args, "shift_x_px", None)
    shift_y = getattr(args, "shift_y_px", None)
    if shift_x is None:
        shift_x = getattr(args, "shift_px", None) or shift_px
    if shift_y is None:
        shift_y = getattr(args, "shift_px", None) or shift_px
    hw.perturb_theta_sigma = math.radians(theta_deg)
    hw.perturb_x_sigma_px = shift_x
    hw.perturb_y_sigma_px = shift_y
    hw.sdt_stroke_width = getattr(args, "stroke_width_px", None) or hw.sdt_stroke_width
    hw.advance_jitter_sigma_ratio = getattr(args, "advance_jitter", None) or glyph_values["advance"]
    hw.elastic_strength_ratio = getattr(args, "elastic", None) or glyph_values["elastic"]
    hw.baseline_wave_amplitude_ratio = getattr(args, "baseline_wave", None) or glyph_values["baseline"]
    hw.math_perturb_y_sigma_ratio = max(0.01, glyph_values["baseline"] * 0.8)
    hw.sdt_width_jitter = getattr(args, "stroke_width_jitter", None) or ink_values["width_jitter"]
    hw.ink_density_jitter = getattr(args, "ink_density", None) or ink_values["ink_density"]
    hw.dry_brush_probability = getattr(args, "dry_brush", None) or ink_values["dry_brush"]
    hw.stroke_weight_variation_sigma_ratio = ink_values["stroke_var"]
    hw.sdt_coordinate_jitter = 0.6 + 2.0 * (hw.sdt_width_jitter - 0.1)
    return {
        "theta_deg": theta_deg,
        "shift_x_px": shift_x,
        "shift_y_px": shift_y,
        "stroke_width_px": hw.sdt_stroke_width,
        "advance": hw.advance_jitter_sigma_ratio,
        "elastic": hw.elastic_strength_ratio,
        "baseline": hw.baseline_wave_amplitude_ratio,
        "width_jitter": hw.sdt_width_jitter,
        "ink_density": hw.ink_density_jitter,
        "dry_brush": hw.dry_brush_probability,
        "stroke_var": hw.stroke_weight_variation_sigma_ratio,
    }


def split_units(source: str) -> list[str]:
    """Blank lines separate blocks; $$ blocks, fences and list runs stay whole."""
    units: list[str] = []
    current: list[str] = []
    in_display_math = False
    in_fence = False
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            current.append(line)
            if not in_fence:
                units.append("\n".join(current).strip())
                current = []
            continue
        if in_fence:
            current.append(line)
            continue
        if stripped.startswith("$$"):
            # `$$...$$` on a single line opens and closes at once; toggling on the
            # opening token alone swallowed the following paragraphs into the block.
            single_line = len(stripped) > 4 and stripped.endswith("$$") and not stripped.startswith("$$$$")
            if single_line and not in_display_math:
                units.append(stripped)
                current = []
                continue
            in_display_math = not in_display_math
            current.append(line)
            if not in_display_math:
                units.append("\n".join(current).strip())
                current = []
            continue
        if in_display_math:
            current.append(line)
            continue
        if not stripped:
            if current:
                units.append("\n".join(current).strip())
                current = []
            continue
        current.append(line)
    if current:
        units.append("\n".join(current).strip())
    return [unit for unit in units if unit]


def split_sentences(text: str) -> list[str]:
    """Split flowing prose at sentence ends; inline math blocks are never cut."""
    parts: list[str] = []
    buffer = ""
    in_math = False
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            buffer += text[index : index + 2]
            index += 2
            continue
        if char == "$":
            in_math = not in_math
        buffer += char
        index += 1
        if char in SENTENCE_ENDS and not in_math:
            parts.append(buffer.strip())
            buffer = ""
    if buffer.strip():
        parts.append(buffer.strip())
    return parts


def split_long_text(unit: str, limit: int, config: ReportConfig, base_dir: Path, dpi: int, width_mm: float) -> list[Fragment]:
    """Break a paragraph that does not fit a column into continuation parts.

    Splitting happens only at sentence ends, and every continuation is prefixed
    with <noindent> so the engine keeps the paragraph's first-line indent only once.
    """
    parts = split_sentences(unit)
    if len(parts) < 2:
        return []
    half = len("".join(parts)) / 2
    cut, running = 1, 0
    for index, part in enumerate(parts[:-1], start=1):
        running += len(part)
        cut = index
        if running >= half:
            break
    chunks = ["".join(parts[:cut]), "<noindent>" + "".join(parts[cut:])]
    fragments: list[Fragment] = []
    gap = mm_to_px(config.layout.paragraph_gap_mm, dpi)
    for chunk in chunks:
        images, _ = render_md(chunk, config, base_dir, dpi, width_mm)
        for image in images:
            fragments.append(Fragment(image, 0))
    if fragments:
        fragments[-1].gap = gap  # the seam inside a paragraph must not add a gap
    return fragments



def parse_space_range(value: str, default: tuple[int, int] = (2, 4)) -> tuple[int, int]:
    """Parse '2-4' / '3' / '2..4' into an inclusive (min, max) range; '0' disables."""
    if value is None:
        return default
    text = str(value).strip().replace("..", "-").replace("~", "-").replace("—", "-")
    if not text:
        return default
    try:
        if "-" in text:
            low, high = (int(piece) for piece in text.split("-", 1))
        else:
            low = high = int(text)
    except ValueError:
        return default
    low, high = max(0, low), max(0, high)
    if high == 0:
        return (0, 0)
    return (low if low <= high else high, high if low <= high else low)


def indent_lines(
    image: Image.Image,
    low: int,
    high: int,
    em_px: int,
    rng: random.Random,
    canvas_px: int | None = None,
) -> Image.Image:
    """Give every text line its own random left indent of low..high full-width spaces.

    Lines are found as ink bands so each wrapped line drifts independently, like a
    hand that restarts a line a little further in. A line already close to the right
    edge only gets the slack it has, so long lines still start at the margin.
    """
    if high <= 0 or em_px <= 0:
        return image
    bands = _ink_bands(image)
    if not bands:
        return image
    width = max(image.width, canvas_px or image.width)
    out = Image.new("RGBA", (width, image.height), (0, 0, 0, 0))
    for top, bottom in bands:
        band = image.crop((0, top, image.width, bottom + 1))
        ink = band.getchannel("A").getbbox()
        if ink is None:
            continue
        slack = max(0, width - ink[2])
        shift = min(rng.randint(low, high) * em_px, slack)
        out.alpha_composite(band, (shift, top))
    return out


def is_text_only(unit: str) -> bool:
    first = unit.lstrip()
    return not first.startswith(("$$", "#", "|", "!", "- ", "* ")) and "$$" not in unit


CORRECTION_HEADS = ("订正", "更正", "改正", "纠错", "修正")
CORRECTION_TAGS = ("【订正】", "【更正】", "[订正]", "[更正]", "（订正）", "（更正）")


def first_text(unit: str) -> str:
    """First content line of a block, with layout markup stripped."""
    text = unit.lstrip()
    while text:
        if text.startswith("<noindent>"):
            text = text[len("<noindent>"):].lstrip()
        elif text.startswith("<p>"):
            text = text[3:].lstrip()
        elif text.startswith(">"):
            text = text[1:].lstrip()
        elif text.startswith(("**", "__")):
            text = text[2:].lstrip()
        else:
            break
    head = text.splitlines()[0] if text else ""
    return head.lstrip("#*-–— \t").strip()


def is_correction(unit: str) -> bool:
    """A correction block: starts with 订正/更正/... or carries a bracketed tag."""
    if any(first_text(unit).startswith(prefix) for prefix in CORRECTION_HEADS):
        return True
    return any(tag in unit for tag in CORRECTION_TAGS)


def is_correction_label(unit: str) -> bool:
    """A block that is nothing but the marker word: it opens a correction region."""
    return first_text(unit).rstrip("：:。.") in CORRECTION_HEADS


def clone_with_ink(config: ReportConfig, ink_color: str) -> ReportConfig:
    """Copy of the config that writes in another ink colour (corrections)."""
    clone = ReportConfig()
    clone.page = type(config.page)(**config.page.__dict__)
    clone.background = type(config.background)(**config.background.__dict__)
    clone.handwriting = type(config.handwriting)(**config.handwriting.__dict__)
    clone.layout = type(config.layout)(**config.layout.__dict__)
    clone.handwriting.ink_color = ink_color
    return clone


def unit_gap_px(unit: str, config: ReportConfig, dpi: int) -> int:
    stripped = unit.lstrip()
    if stripped.startswith("$$"):
        return mm_to_px(config.layout.formula_gap_mm, dpi)
    if stripped.startswith("#"):
        return mm_to_px(config.layout.heading_gap_after_mm, dpi)
    return mm_to_px(config.layout.paragraph_gap_mm, dpi)


# ── paper ────────────────────────────────────────────────────────────────────


def make_paper(config: ReportConfig, size: tuple[int, int], dpi: int) -> Image.Image:
    page = Image.new("RGBA", size, color(config.background.paper_color, 255))
    style = config.background.style.lower()
    if style == "plain":
        return page
    draw = ImageDraw.Draw(page)
    line_color = color(config.background.line_color, 160)
    if style == "lined":
        gap = mm_to_px(config.background.line_gap_mm, dpi)
        for y in range(gap // 2, size[1], gap):
            draw.line((0, y, size[0], y), fill=line_color, width=1)
    elif style == "grid":
        gap = mm_to_px(config.background.grid_size_mm, dpi)
        for x in range(0, size[0], gap):
            draw.line((x, 0, x, size[1]), fill=line_color, width=1)
        for y in range(0, size[1], gap):
            draw.line((0, y, size[0], y), fill=line_color, width=1)
    elif style == "dot":
        gap = mm_to_px(config.background.dot_gap_mm, dpi)
        radius = max(1, config.background.dot_radius_px)
        for x in range(0, size[0], gap):
            for y in range(0, size[1], gap):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=line_color)
    return page


def load_paper(path: Path | None, config: ReportConfig, size: tuple[int, int]) -> Image.Image:
    if path is None:
        return make_paper(config, size, config.page.dpi)
    if path.suffix.lower() != ".pdf":
        return ImageOps.fit(Image.open(path).convert("RGBA"), size, method=Image.Resampling.LANCZOS)
    document = fitz.open(str(path))
    page = document.load_page(0)
    scale = config.page.dpi / 72.0
    pixmap = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
    image = Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples).convert("RGBA")
    document.close()
    return ImageOps.fit(image, size, method=Image.Resampling.LANCZOS)


# ── rendering ────────────────────────────────────────────────────────────────


def ink_crop(image: Image.Image) -> Image.Image | None:
    box = image.getchannel("A").getbbox()
    if not box:
        return None
    return image.crop((0, box[1], image.width, box[3]))


_RENDER_CACHE: dict[tuple, tuple[list[Image.Image], float]] = {}


def _render_key(md: str, config: ReportConfig, dpi: int, width_mm: float) -> tuple:
    hw = config.handwriting
    return (
        md,
        round(width_mm, 3),
        dpi,
        hw.ink_color,
        hw.body_font_pt,
        hw.math_font_pt,
        hw.code_font_pt,
        hw.seed,
    )


def render_md(
    md: str, config: ReportConfig, base_dir: Path, dpi: int, width_mm: float
) -> tuple[list[Image.Image], float]:
    key = _render_key(md, config, dpi, width_mm)
    cached = _RENDER_CACHE.get(key)
    if cached is not None:
        return cached
    result = _render_md_uncached(md, config, base_dir, dpi, width_mm)
    if len(_RENDER_CACHE) > 4096:
        _RENDER_CACHE.clear()
    _RENDER_CACHE[key] = result
    return result


def _render_md_uncached(
    md: str, config: ReportConfig, base_dir: Path, dpi: int, width_mm: float
) -> tuple[list[Image.Image], float]:
    unit_config = ReportConfig()
    unit_config.page = type(config.page)(**{**config.page.__dict__, "dpi": dpi, "width_mm": width_mm})
    unit_config.background = type(config.background)(**config.background.__dict__)
    unit_config.handwriting = type(config.handwriting)(**config.handwriting.__dict__)
    unit_config.layout = type(config.layout)(**config.layout.__dict__)
    unit_config.page.margin_top_mm = 0.0
    unit_config.page.margin_bottom_mm = 0.0
    unit_config.page.height_mm = 400.0  # a single block never paginates on its own
    renderer = FragmentRenderer(unit_config, base_dir=base_dir)
    pages = renderer.render(parse_markdown(md))
    crops = [crop for page in pages if (crop := ink_crop(page)) is not None]
    return crops, renderer.formula_renderer.shrink


def _ink_bands(image: Image.Image, threshold: int = 6) -> list[tuple[int, int]]:
    """Vertical ink bands (top, bottom) of the fragment; numpy keeps it exact."""
    import numpy as np

    rows = np.asarray(image.getchannel("A")).max(axis=1) > threshold
    bands: list[tuple[int, int]] = []
    start = None
    for y, on in enumerate(rows):
        if on and start is None:
            start = y
        elif not on and start is not None:
            bands.append((start, y - 1))
            start = None
    if start is not None:
        bands.append((start, image.height - 1))
    return bands


def last_line_width(image: Image.Image) -> int:
    """Ink width of the final text line, used to spot an orphaned trailing glyph."""
    bands = _ink_bands(image)
    if not bands:
        return 0
    top, bottom = bands[-1]
    box = image.getchannel("A").crop((0, top, image.width, bottom + 1)).getbbox()
    return 0 if box is None else box[2] - box[0]


def first_ink_bottom(image: Image.Image) -> int:
    """Bottom row of the first ink band — a baseline proxy for ruling snap."""
    bands = _ink_bands(image)
    return bands[0][1] if bands else 0



def _wrap_formula_unit(
    unit: str,
    config: ReportConfig,
    base_dir: Path,
    dpi: int,
    column_mm: float,
    natural_px: int | None = None,
    min_scale: float = 0.72,
) -> list[Fragment]:
    """Break an over-wide display formula inside the maths, not across fragments.

    The rows are joined with a top-level `\\` so the engine lays them out as one
    display block. One fragment per formula keeps the packer honest: splitting a
    formula into separate fragments let its tail drift into the other column.
    """
    body = unit.strip()
    if body.startswith("$$"):
        body = body[2:]
    if body.endswith("$$"):
        body = body[:-2]
    body = body.strip()
    if not body:
        return []
    budget = mm_to_px(column_mm, dpi) - 2 * mm_to_px(config.page.margin_left_mm, dpi)
    if natural_px is None:
        images, _ = render_md(f"$$\n{body}\n$$", config, base_dir, dpi, 2000.0)
        box = images[0].getchannel("A").getbbox() if images else None
        natural_px = (box[2] - box[0]) if box else budget
    lines = wrap_display(body, budget, natural_px)
    if len(lines) < 2:
        return []
    joined = "$$\n" + " \\\\\n".join(lines) + "\n$$"
    images, shrink = render_md(joined, config, base_dir, dpi, column_mm)
    if shrink < min_scale:
        return []  # still too wide as rows: let the caller span the columns
    gap = mm_to_px(config.layout.formula_gap_mm, dpi)
    return [Fragment(image, gap, False, unit, False) for image in images]


def is_code_unit(unit: str) -> bool:
    return unit.lstrip().startswith("```")



def cap_code_perturbation(config: ReportConfig) -> None:
    """Keep code listings legible: they inherit at most the medium glyph/ink level.

    Prose can be as messy as the user likes; code that cannot be read is useless.
    """
    hw = config.handwriting
    hw.perturb_theta_sigma = min(hw.perturb_theta_sigma, math.radians(1.6))
    hw.perturb_x_sigma_px = min(hw.perturb_x_sigma_px or 0.0, 1.2) or None
    hw.perturb_y_sigma_px = min(hw.perturb_y_sigma_px or 0.0, 1.6) or None
    # No advance jitter and no baseline wave: code lives on a grid, and per-glyph
    # advance wobble is exactly what destroys indent steps and column alignment.
    hw.advance_jitter_sigma_ratio = 0.0
    hw.baseline_wave_amplitude_ratio = min(hw.baseline_wave_amplitude_ratio, 0.01)
    hw.sdt_width_jitter = min(hw.sdt_width_jitter, 0.20)
    hw.ink_density_jitter = min(hw.ink_density_jitter, 0.12)
    hw.dry_brush_probability = min(hw.dry_brush_probability, 0.12)
    hw.elastic_strength_ratio = min(hw.elastic_strength_ratio, 0.007)


def render_code_unit(
    unit: str,
    config: ReportConfig,
    base_dir: Path,
    dpi: int,
    paper_mm: float,
    available: int,
    margin_mm: float | None = None,
    forced_pt: float | None = None,
) -> tuple[list[Image.Image], float, float]:
    """Render a code block across the whole page.

    The listing owns one column that spans the sheet, so its type size follows the
    body size by default and only shrinks when the block genuinely does not fit a
    page. Returns (images, used_pt, page_usage_ratio).
    """
    side = config.page.margin_left_mm if margin_mm is None else margin_mm
    body_pt = config.handwriting.body_font_pt
    if forced_pt:
        candidates = [forced_pt]
    else:
        candidates = [body_pt] + [round(body_pt * f, 1) for f in (0.95, 0.9, 0.85, 0.8, 0.75, 0.7, 0.65, 0.6, 0.55, 0.5, 0.45)]
    chosen: tuple[list[Image.Image], float, float] = ([], candidates[0], 0.0)
    for pt in candidates:
        candidate = ReportConfig()
        candidate.page = type(config.page)(**config.page.__dict__)
        candidate.background = type(config.background)(**config.background.__dict__)
        candidate.handwriting = type(config.handwriting)(**config.handwriting.__dict__)
        candidate.layout = type(config.layout)(**config.layout.__dict__)
        candidate.handwriting.code_font_pt = pt
        cap_code_perturbation(candidate)
        candidate.page.margin_left_mm = side
        candidate.page.margin_right_mm = side
        images, _ = render_md(unit, candidate, base_dir, dpi, paper_mm)
        height = sum(image.height for image in images)
        chosen = (images, pt, height / available if available else 0.0)
        if height <= available:
            break
    return chosen


def build_fragments(
    units: list[str], config: ReportConfig, base_dir: Path, dpi: int, sheet: Sheet, args
) -> list[Fragment]:
    fragments: list[Fragment] = []
    column_mm = sheet.column_width / dpi * 25.4
    column_px = sheet.column_width
    paper_mm = sheet.width / dpi * 25.4
    question = -1
    indent_low, indent_high = parse_space_range(args.line_indent, (2, 4))
    em_px = pt_to_px(config.handwriting.body_font_pt, dpi)
    # The unit is rendered into a box narrower by the deepest indent, but the ink
    # already stops one pad short of it, so that pad is reusable headroom.
    text_mm = column_mm
    if indent_high > 0:
        indent_mm = indent_high * em_px / dpi * 25.4
        text_mm = max(column_mm * 0.6, column_mm - indent_mm + args.pad_mm)
    indent_rng = random.Random(f"{config.handwriting.seed}:indent")
    indented = 0
    correction_color = str(getattr(args, "correction_color", "") or "").strip()
    if correction_color.lower() in ("", "0", "none", "off", "no"):
        correction_color = ""
    correction_cfg = clone_with_ink(config, correction_color) if correction_color else config
    corrections = 0
    in_correction = False
    for unit in units:
        if QUESTION_START.match(unit):
            question += 1
            in_correction = False
        if correction_color and is_correction_label(unit):
            in_correction = True
        if is_code_unit(unit):
            images, used_pt, usage = render_code_unit(
                unit, config, base_dir, dpi, paper_mm, sheet.available,
                args.code_margin_mm, args.code_font_pt,
            )
            for image in images:
                if image.width != sheet.width:
                    print(f"[warn] code block is {image.width}px wide, page is {sheet.width}px")
                fragments.append(
                    Fragment(image, mm_to_px(config.layout.paragraph_gap_mm, dpi), True, unit, False, "code", question)
                )
            print(
                f"[info] code block: page-wide {images[0].width}px x {sum(i.height for i in images)}px "
                f"@ {used_pt:.1f}pt (fills {usage:.0%} of page height), "
                f"side margin {args.code_margin_mm if args.code_margin_mm is not None else args.pad_mm:g}mm"
            )
            continue
        # Text lines get a random 2-4 space left indent, so they must be laid out in a
        # narrower box: otherwise every wrapped line fills the column and there is no
        # room to shift it right. Formulas keep the full column width.
        unit_mm = text_mm if is_text_only(unit) else column_mm
        correction = bool(correction_color) and (in_correction or is_correction(unit))
        cfg = correction_cfg if correction else config
        if correction:
            corrections += 1
        images, shrink = render_md(unit, cfg, base_dir, dpi, unit_mm)
        # Only a display formula may leave its column. Prose stays put even when an
        # inline formula had to be squeezed: a page-wide paragraph is a much louder
        # tell than a slightly narrow inline symbol. A formula that only needs a mild
        # squeeze stays in the column too — wrapping it costs several extra renders
        # and buys typography nobody asked for.
        wide = shrink < args.formula_squeeze and unit.lstrip().startswith("$$")
        if wide and args.wrap_formulas and unit.lstrip().startswith("$$") and "\\begin{" not in unit:
            content_px = mm_to_px(unit_mm, dpi) - 2 * mm_to_px(cfg.page.margin_left_mm, dpi)
            natural = round(content_px / shrink) if shrink > 0.02 else None
            wrapped = _wrap_formula_unit(unit, cfg, base_dir, dpi, column_mm, natural)
            if wrapped:
                for fragment in wrapped:
                    fragment.question = question
                fragments.extend(wrapped)
                continue
        if wide:
            images, _ = render_md(unit, cfg, base_dir, dpi, paper_mm)
        elif args.split and is_text_only(unit) and sum(image.height for image in images) > sheet.available * args.split_threshold:
            pieces = split_long_text(unit, sheet.available, cfg, base_dir, dpi, unit_mm)
            if len(pieces) > 1:
                for fragment in pieces:
                    fragment.question = question
                    if indent_high > 0:
                        fragment.image = indent_lines(
                            fragment.image, indent_low, indent_high, em_px, indent_rng, column_px
                        )
                fragments.extend(pieces)
                continue
        if args.orphan_retry and not wide and is_text_only(unit) and images:
            images = retry_orphan(unit, images, cfg, base_dir, dpi, unit_mm, sheet)
        if not wide and indent_high > 0 and is_text_only(unit) and images:
            images = [
                indent_lines(image, indent_low, indent_high, em_px, indent_rng, column_px)
                for image in images
            ]
            indented += 1
        gap = unit_gap_px(unit, config, dpi)
        kind = "formula" if unit.lstrip().startswith("$$") else "text"
        for image in images:
            fragments.append(Fragment(image, gap, wide, unit, is_text_only(unit), kind, question))
    # A display formula needs its own breathing room above as well: the engine
    # applies formula_gap symmetrically, but the cropped fragment lost the top half.
    formula_gap = mm_to_px(config.layout.formula_gap_mm, dpi)
    gap_low, gap_high = parse_space_range(args.question_gap_lines, (2, 4))
    line_px = max(1, round(pt_to_px(config.handwriting.body_font_pt, dpi) * config.handwriting.line_spacing))
    gap_rng = random.Random(f"{config.handwriting.seed}:qgap")
    for index, fragment in enumerate(fragments):
        if fragment.kind == "formula" and index:
            fragments[index - 1].gap = max(fragments[index - 1].gap, formula_gap)
    if indented:
        print(f"[info] line indent: {indented} text block(s), {indent_low}-{indent_high} full-width spaces per line")
    if corrections:
        print(f"[info] correction blocks: {corrections} rendered in {correction_color}")
    # Extra room between questions: 2-4 blank lines, drawn per boundary, so the
    # sheet does not run like one block and no two gaps look the same.
    for index in range(1, len(fragments)):
        previous, current = fragments[index - 1], fragments[index]
        if current.question != previous.question and current.kind != "code" and gap_high > 0:
            previous.gap = max(previous.gap, gap_rng.randint(gap_low, gap_high) * line_px)
    return fragments

def retry_orphan(
    unit: str,
    images: list[Image.Image],
    config: ReportConfig,
    base_dir: Path,
    dpi: int,
    column_mm: float,
    sheet: Sheet,
) -> list[Image.Image]:
    """Nudge tracking tighter until the trailing line is no longer a lone glyph."""
    threshold = sheet.column_width * 0.14
    best = images
    best_width = last_line_width(images[-1])
    if best_width >= threshold:
        return images
    for step in (0.8, 1.4, 2.0, 2.6, 3.2, 4.0, 5.0):
        tight = ReportConfig()
        tight.page = type(config.page)(**config.page.__dict__)
        tight.background = type(config.background)(**config.background.__dict__)
        tight.handwriting = type(config.handwriting)(**config.handwriting.__dict__)
        tight.layout = type(config.layout)(**config.layout.__dict__)
        tight.handwriting.word_spacing_px = config.handwriting.word_spacing_px - step
        candidate, shrink = render_md(unit, tight, base_dir, dpi, column_mm)
        if shrink < 0.99 or not candidate:
            continue
        width = last_line_width(candidate[-1])
        if width > best_width:
            best, best_width = candidate, width
        if width >= threshold:
            break
    return best


# ── packing ──────────────────────────────────────────────────────────────────


def plan_sequential(
    fragments: list[Fragment],
    sheet: Sheet,
    start_y: int | None = None,
    bands: list[tuple[float, float, float, float]] | None = None,
) -> tuple[list[list[_Placed]], int, list[tuple[float, float, float, float]]]:
    """Fill columns top-down; spanning blocks keep a clear band across the page."""
    buckets: list[list[Fragment]] = [[] for _ in range(sheet.columns)]
    blocked: list[tuple[float, float, float, float]] = list(bands or [])
    origin = sheet.top if start_y is None else start_y
    cursors = [origin] * sheet.columns
    col = 0
    consumed = 0

    def free_y(y: float, height: int, x0: float, x1: float) -> float:
        moved = True
        while moved:
            moved = False
            for bx0, bx1, by0, by1 in blocked:
                if x1 <= bx0 or x0 >= bx1:
                    continue
                if y < by1 and y + height > by0:
                    y = by1
                    moved = True
        return y

    for index, fragment in enumerate(fragments):
        if fragment.kind == "code":
            break  # code blocks are placed by the page loop, always first on a page
        if fragment.wide:
            y = free_y(max(cursors), fragment.height, 0, sheet.width)
            if y + fragment.height > sheet.bottom:
                break
            buckets[0].append(_Placed(fragment, 0, y))
            blocked.append((0, sheet.width, y, y + fragment.height))
            cursors[0] = y + fragment.height + fragment.gap
            consumed += 1
            continue
        # A heading that lands alone at the column foot reads like a machine layout
        # (or a careless hand): require room for the block that follows it too.
        needed = fragment.height
        if index + 1 < len(fragments) and fragment.source.lstrip().startswith("#"):
            needed += fragments[index + 1].height + fragments[index + 1].gap
        placed = False
        while col < sheet.columns:
            y = free_y(cursors[col], fragment.height, col * sheet.column_width, (col + 1) * sheet.column_width)
            if y + needed <= sheet.bottom:
                buckets[col].append(_Placed(fragment, col, y))
                cursors[col] = y + fragment.height + fragment.gap
                consumed += 1
                placed = True
                break
            col += 1
        if not placed:
            break
    return buckets, consumed, blocked


@dataclass
class _Placed:
    fragment: Fragment
    column: int
    y: int


def stack_height(fragments: list[Fragment]) -> int:
    return sum(fragment.height + fragment.gap for fragment in fragments)



BREAK_AFTER = ("=", "+", "-", "\\times", "\\div", "\\cdot", "(", "[", "\\left(")


def _top_level_breaks(latex: str) -> list[int]:
    """Indexes right after a top-level '=', binary operator or opening bracket."""
    breaks: list[int] = []
    depth = 0
    index = 0
    while index < len(latex):
        char = latex[index]
        if char == "\\":
            for token in BREAK_AFTER[2:]:
                if latex.startswith(token, index):
                    if depth == 0:
                        breaks.append(index + len(token))
                    index += len(token) - 1
                    break
            else:
                if latex.startswith("\\{", index):
                    depth += 1
                    index += 1
                elif latex.startswith("\\}", index):
                    depth = max(0, depth - 1)
                    index += 1
        elif char in "{":
            depth += 1
        elif char in "}":
            depth = max(0, depth - 1)
        elif char == "(" or char == "[":
            if depth == 0:
                breaks.append(index + 1)
        elif char == "=" or char == "+" or char == "-" or char == "*":
            if depth == 0 and index + 1 < len(latex) and latex[index + 1] not in "0123456789 " and char == "-" and index == 0:
                pass
            elif depth == 0:
                breaks.append(index + 1)
        index += 1
    return sorted({value for value in breaks if 0 < value < len(latex)})


def _glyph_weight(text: str) -> int:
    """Rough visible width of a LaTeX fragment, in glyph units.

    Only used to distribute a known total width across line breaks, so the absolute
    value does not matter — LaTeX commands and layout braces count zero.
    """
    weight = 0.0
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            match = re.match(r"\\[A-Za-z]+", text[index:])
            if match:
                name = match.group(0)
                index += len(name)
                if name in ("\\ ", "\\quad", "\\qquad"):
                    weight += 0.5
                elif name in ("\\frac", "\\dfrac", "\\sqrt", "\\sum", "\\Phi"):
                    weight += 0.3
                continue
            index += 2
            weight += 1.0
            continue
        if char in "{}^_!&":
            index += 1
            continue
        weight += 0.4 if char in "()[]|,." else 1.0
        index += 1
    return int(math.ceil(max(1.0, weight)))


def wrap_display(latex: str, budget: int, natural_width: int, max_lines: int = 6) -> list[str]:
    """Split an over-wide display formula at allowed break points.

    Widths are estimated from glyph counts scaled to the formula's known natural
    width instead of being measured: every measurement here would be a full formula
    render (~1s), and a long formula needs a dozen of them.
    """
    total = _glyph_weight(latex)
    per_unit = natural_width / total
    lines: list[str] = []
    pending = latex.strip()
    while len(lines) < max_lines and _glyph_weight(pending) * per_unit > budget:
        breaks = _top_level_breaks(pending)
        if not breaks:
            break
        target = budget / per_unit
        cut, widest = 0, 0.0
        for candidate in breaks:
            weight = _glyph_weight(pending[:candidate].strip())
            if weight <= target and weight > widest:
                cut, widest = candidate, weight
        if not cut:
            break
        # Prefer breaking after '=' when that still leaves a reasonably full line.
        preferred = [
            candidate
            for candidate in breaks
            if candidate <= cut
            and pending[:candidate].strip().endswith("=")
            and _glyph_weight(pending[:candidate].strip()) >= widest * 0.55
        ]
        if preferred:
            cut = max(preferred)
        lines.append(pending[:cut].strip())
        pending = pending[cut:].strip()
    lines.append(pending)
    return [line for line in lines if line]


QUESTION_START = re.compile(r"^\s*(?:第\s*\d+\s*题|[(（]\s*\d+\s*[)）]|\d+\s*[.、)]|#{1,6}\s)")


def group_fragments(fragments: list[Fragment]) -> list[list[Fragment]]:
    """Keep each numbered question and its solution in the same column."""
    groups: list[list[Fragment]] = []
    for fragment in fragments:
        if not groups or QUESTION_START.match(fragment.source):
            groups.append([fragment])
        else:
            groups[-1].append(fragment)
    return groups


def balance_tail(fragments: list[Fragment], sheet: Sheet) -> list[list[Fragment]] | None:
    """Split the tail of the document across two columns, at question boundaries."""
    if not fragments or any(fragment.wide for fragment in fragments):
        return None
    groups = group_fragments(fragments)
    if len(groups) < 2:
        return None
    total = stack_height(fragments)
    if total > 2 * sheet.available:
        return None
    target = total / 2
    best_split, best_delta, running = None, None, 0
    for index, group in enumerate(groups[:-1]):
        running += stack_height(group)
        if running > sheet.available:
            break
        delta = abs(running - target)
        if best_delta is None or delta < best_delta:
            best_split, best_delta = index + 1, delta
    if best_split is None:
        return None
    first = [fragment for group in groups[:best_split] for fragment in group]
    second = [fragment for group in groups[best_split:] for fragment in group]
    if stack_height(second) > sheet.available:
        return None
    return [first, second]


def snap_shift(image: Image.Image, y: int, sheet: Sheet) -> int:
    """Smallest shift that puts the block's first baseline on a ruling."""
    if sheet.rule <= 0:
        return 0
    baseline = y + first_ink_bottom(image)
    offset = sheet.rule // 2
    shift = (offset - baseline) % sheet.rule
    if shift > sheet.rule // 2:
        shift -= sheet.rule
    return shift


def _collides(y: float, height: int, x0: float, x1: float, bands: list[tuple[float, float, float, float]]) -> bool:
    for bx0, bx1, by0, by1 in bands:
        if x1 <= bx0 or x0 >= bx1:
            continue
        if y < by1 and y + height > by0:
            return True
    return False


def compose_page(
    buckets: list[list[_Placed]],
    bands: list[tuple[float, float, float, float]],
    sheet: Sheet,
    rng: random.Random,
    jitter: float,
    snap: bool,
    question_jitter: float = 0.0,
    base: Image.Image | None = None,
    block_shift_x: float = 0.0,
) -> Image.Image:
    page = base.copy() if base is not None else sheet.base.copy()
    def question_offset(question: int) -> tuple[int, int]:
        if question not in offsets_seen:
            offsets_seen[question] = (
                round(rng.uniform(-question_jitter, question_jitter)),
                round(rng.uniform(-question_jitter / 3, question_jitter / 3)),
            )
        return offsets_seen[question]
    for column, placed_items in enumerate(buckets):
        cursor = sheet.top
        x0 = column * sheet.column_width
        x1 = x0 + sheet.column_width
        for item in placed_items:
            fragment = item.fragment
            x = x0 + round(rng.uniform(-block_shift_x, block_shift_x))
            qdx, qdy = (0, 0)
            if fragment.kind != "code":
                qdx, qdy = question_offset(fragment.question)
                x += qdx
            base_y = item.y + qdy + round(rng.uniform(-jitter, jitter))
            y = base_y
            if snap and not fragment.wide:
                target = base_y + snap_shift(fragment.image, item.y, sheet)
                # Accept the snap only when it stays clear of the block above, the
                # page bottom and any cross-column band; otherwise keep the plan.
                if (
                    target >= cursor
                    and target + fragment.height <= sheet.bottom
                    and not _collides(target, fragment.height, x0, x1, bands)
                ):
                    y = target
            page.alpha_composite(
                fragment.image, (max(0, min(x, sheet.width - fragment.image.width)), max(0, y))
            )
            cursor = y + fragment.height + 2
    return page


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Lay a handwritten answer document out as a two-column sheet.")
    parser.add_argument("input", help="Input Markdown answer document.")
    parser.add_argument("-o", "--output", default="output/twocol/answers.pdf", help="Output PDF path.")
    parser.add_argument("-c", "--config", help="Optional JSON config (fonts, ink, gaps, sizes).")
    parser.add_argument("--paper", help="Paper background: PDF or image (e.g. background/空白.pdf).")
    parser.add_argument("--columns", type=int, default=2, help="Columns per page (default 2).")
    parser.add_argument("--dpi", type=int, default=200, help="Render DPI (default 200).")
    parser.add_argument("--pad-mm", type=float, default=8.0, help="Margin inside each column, mm.")
    parser.add_argument("--top-mm", type=float, default=12.0, help="Offset from page top, mm.")
    parser.add_argument("--bottom-mm", type=float, default=12.0, help="Keep-out band at page bottom, mm.")
    parser.add_argument("--jitter-px", type=float, default=3.0, help="Per-block offset jitter, px.")
    parser.add_argument("--glyph-perturb", choices=["low", "medium", "high"], default="medium", help="Glyph perturbation level (rotation/shift/elastic/baseline).")
    parser.add_argument("--ink-perturb", choices=["low", "medium", "high"], default="medium", help="Ink perturbation level (stroke width/density/dry brush).")
    parser.add_argument("--theta-deg", type=float, help="Per-character rotation std in degrees (overrides preset).")
    parser.add_argument("--shift-px", type=float, help="Per-character x and y shift std in px (sets both axes).")
    parser.add_argument("--shift-x-px", type=float, help="Per-character horizontal shift std, px (overrides preset).")
    parser.add_argument("--shift-y-px", type=float, help="Per-character vertical offset std, px (overrides preset).")
    parser.add_argument("--stroke-width-px", type=float, help="Base ink stroke width in SDT units (default 16; 12 thin, 22 thick).")
    parser.add_argument("--block-shift-x-px", type=float, default=4.0, help="Per-block (paragraph/formula) horizontal offset std, px.")
    parser.add_argument("--line-indent", default="0-2", help="Random leading full-width spaces per rendered text line, e.g. '0-2'; '0' disables.")
    parser.add_argument("--advance-jitter", type=float, help="Character advance jitter ratio (overrides preset).")
    parser.add_argument("--elastic", type=float, help="Elastic warp strength ratio (overrides preset).")
    parser.add_argument("--baseline-wave", type=float, help="Baseline wave amplitude ratio (overrides preset).")
    parser.add_argument("--stroke-width-jitter", type=float, help="Relative stroke width variation (overrides preset).")
    parser.add_argument("--ink-density", type=float, help="Ink density variation 0-1 (overrides preset).")
    parser.add_argument("--dry-brush", type=float, help="Dry brush probability 0-1 (overrides preset).")
    parser.add_argument("--correction-color", default="#C62828", help="Ink colour for correction blocks (订正/更正/【订正】); '0' keeps them black.")
    parser.add_argument("--question-gap-lines", default="2-4", help="Random blank lines inserted before each question, e.g. '2-4'; '0' disables.")
    parser.add_argument("--question-jitter-x-px", type=float, default=10.0, help="Per-question horizontal offset jitter, px.")
    parser.add_argument("--question-jitter-y-px", type=float, default=3.0, help="Per-question vertical drift, px.")
    parser.add_argument("--code-font-pt", type=float, help="Force code font size instead of auto-shrinking.")
    parser.add_argument("--code-margin-mm", type=float, help="Side margin for code blocks (default: column pad).")
    parser.add_argument("--justify", action="store_true", help="Keep right-margin stretching (default off).")
    parser.add_argument("--seed", help="Override random seed.")
    parser.add_argument("--png-dir", help="Also write composed page PNGs here.")
    parser.add_argument("--formula-squeeze", type=float, default=0.84, help="A display formula that only needs this much horizontal squeeze stays on one line; below it the formula is broken into rows (default 0.84).")
    parser.add_argument("--no-wrap-formulas", dest="wrap_formulas", action="store_false", help="Disable line-breaking of over-wide display formulas.")
    parser.add_argument("--no-balance", action="store_true", help="Disable tail column balancing.")
    parser.add_argument("--no-split", dest="split", action="store_false", help="Disable sentence-level splitting of long paragraphs.")
    parser.add_argument("--split-threshold", type=float, default=0.6, help="Split a paragraph taller than this fraction of a column (default 0.6).")
    parser.add_argument("--no-orphan-retry", dest="orphan_retry", action="store_false", help="Disable orphan-line retry.")
    parser.add_argument("--snap-rules", action="store_true", help="Snap blocks to the paper ruling (needs --rule-mm).")
    parser.add_argument("--rule-mm", type=float, help="Ruling pitch in mm; defaults to background.line_gap_mm for generated paper.")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source_path = Path(args.input)
    config = load_config(args.config)
    if args.seed is not None:
        config.handwriting.seed = args.seed
    config.page.dpi = args.dpi
    if not args.justify:
        config.layout.justify_paragraphs = False
    if args.code_font_pt:
        config.handwriting.code_font_pt = args.code_font_pt
    size_px = pt_to_px(config.handwriting.body_font_pt, args.dpi)
    offsets_seen.clear()
    preset_values = apply_perturbation_presets(config, args.glyph_perturb, args.ink_perturb, size_px, args)
    validate_layout_options(config)

    dpi = args.dpi
    paper_w_mm, paper_h_mm = config.page.width_mm, config.page.height_mm
    column_w_mm = paper_w_mm / args.columns
    column_px = mm_to_px(column_w_mm, dpi)
    size = (mm_to_px(paper_w_mm, dpi), mm_to_px(paper_h_mm, dpi))
    config.page.margin_left_mm = args.pad_mm
    config.page.margin_right_mm = args.pad_mm
    base_paper = load_paper(Path(args.paper) if args.paper else None, config, size)

    rule_mm = args.rule_mm if args.rule_mm is not None else (
        config.background.line_gap_mm if args.paper is None and config.background.style.lower() in {"lined", "grid"} else None
    )
    rule_px = mm_to_px(rule_mm, dpi) if rule_mm else 0
    sheet = Sheet(
        width=size[0],
        height=size[1],
        columns=args.columns,
        column_width=column_px,
        top=mm_to_px(args.top_mm, dpi),
        bottom=size[1] - mm_to_px(args.bottom_mm, dpi),
        base=base_paper,
        rule=rule_px,
    )

    if args.snap_rules and rule_px:
        pitch = round(pt_to_px(config.handwriting.body_font_pt, dpi) * config.handwriting.line_spacing)
        if abs(pitch - rule_px) / rule_px > 0.15:
            print(
                f"[warn] line pitch {pitch}px does not match ruling {rule_px}px "
                f"(gap {rule_mm:g}mm); only the first line of each block can land on a rule. "
                f"Tune handwriting.line_spacing to about {rule_px / pt_to_px(config.handwriting.body_font_pt, dpi):.2f}."
            )
    units = split_units(source_path.read_text(encoding="utf-8"))
    fragments = build_fragments(units, config, source_path.parent, dpi, sheet, args)

    rng = random.Random(config.handwriting.seed)
    pages: list[Image.Image] = []
    remaining = list(fragments)
    spanning = sum(1 for fragment in fragments if fragment.wide)
    code_pages = 0
    balanced = 0
    start_y = sheet.top
    bands: list[tuple[float, float, float, float]] = []
    page_base: Image.Image | None = None

    def emit(buckets: list[list[_Placed]], page_bands: list[tuple[float, float, float, float]]) -> None:
        nonlocal page_base, start_y, bands
        pages.append(
            compose_page(
                buckets, page_bands, sheet, rng, args.jitter_px, args.snap_rules,
                args.question_jitter_x_px, page_base, args.block_shift_x_px,
            )
        )
        page_base, start_y, bands = None, sheet.top, []

    while remaining:
        if remaining[0].kind == "code":
            # A listing opens its own page; prose may continue beside it below.
            page_base = sheet.base.copy()
            y = sheet.top
            bands = []
            while remaining and remaining[0].kind == "code":
                fragment = remaining.pop(0)
                page_base.alpha_composite(fragment.image, (0, y))
                bands.append((0, sheet.width, y, y + fragment.height))
                y += fragment.height + fragment.gap
                code_pages += 1
            start_y = y
            if not remaining:
                emit([], bands)
                break
            continue

        buckets, consumed, page_bands = plan_sequential(remaining, sheet, start_y, bands)
        if consumed == 0:
            if start_y > sheet.top:
                emit([], bands)
                continue
            buckets = [[_Placed(remaining[0], 0, sheet.top)]]
            page_bands = list(bands)
            consumed = 1
        tail = remaining[consumed:]
        ends_segment = not tail or tail[0].kind == "code"
        if ends_segment and not args.no_balance and start_y == sheet.top and not bands:
            balanced_plan = balance_tail([item.fragment for bucket in buckets for item in bucket], sheet)
            if balanced_plan is not None:
                buckets = []
                for column, bucket in enumerate(balanced_plan):
                    y = sheet.top
                    placed_items = []
                    for fragment in bucket:
                        placed_items.append(_Placed(fragment, column, y))
                        y += fragment.height + fragment.gap
                    buckets.append(placed_items)
                balanced += 1
        emit(buckets, page_bands)
        remaining = tail

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    document = fitz.open()
    for image in pages:
        pdf_page = document.new_page(width=paper_w_mm / 25.4 * 72, height=paper_h_mm / 25.4 * 72)
        temp = output.with_suffix(f".p{len(document)}.jpg")
        # JPEG keeps a 2-page A4 sheet at a few hundred KB instead of tens of MB.
        image.convert("RGB").save(temp, "JPEG", quality=93, subsampling=0)
        pdf_page.insert_image(pdf_page.rect, filename=str(temp))
        temp.unlink()
    document.save(str(output))
    document.close()

    if args.png_dir:
        target = Path(args.png_dir)
        target.mkdir(parents=True, exist_ok=True)
        for number, image in enumerate(pages, 1):
            image.convert("RGB").save(target / f"page-{number}.png", "PNG", dpi=(dpi, dpi))

    print(
        "perturbation glyph=%s ink=%s -> %s"
        % (args.glyph_perturb, args.ink_perturb,
           " ".join(f"{key}={value:g}" for key, value in preset_values.items()))
    )
    if offsets_seen:
        xs = [value[0] for value in offsets_seen.values()]
        ys = [value[1] for value in offsets_seen.values()]
        print(
            f"question offsets: {len(offsets_seen)} questions, x {min(xs)}..{max(xs)}px, "
            f"y {min(ys)}..{max(ys)}px"
        )
    print(
        f"Generated {output}: {len(fragments)} blocks from {len(units)} units "
        f"({spanning} spanning, {balanced} balanced, {code_pages} code page(s)), {len(pages)} page(s), "
        f"column={column_w_mm:.1f}mm at {dpi}dpi ({column_px}px), "
        f"rule={'off' if not rule_px else f'{rule_mm:g}mm'}, ink={config.handwriting.ink_color}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
