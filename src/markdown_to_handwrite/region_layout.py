"""Convert Agent-identified PDF page boxes into validated physical regions."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import fitz as pdf
import numpy as np
from PIL import Image, ImageDraw

from .overlay import PT_PER_MM, check_on_page, digest, page_number, read_object, rect_mm

EDGES = ("left", "top", "right", "bottom")
MIN_CONFIDENCE = 0.8


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")


def number(value: Any, low: float, high: float, label: str) -> float:
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{label}: expected a number between {low:g} and {high:g}")
    return value


def page_geometry(page: pdf.Page) -> dict[str, Any]:
    return {"page": page.number + 1, "size_mm": [page.rect.width / PT_PER_MM, page.rect.height / PT_PER_MM],
            "cropbox_pt": list(page.cropbox), "rotation": page.rotation}


def scan(background: Path, directory: Path, dpi: int, pages: list[int] | None) -> Path:
    number(dpi, 36, 300, "scan dpi")
    with pdf.open(background) as doc:
        selected = sorted(set(pages)) if pages is not None else range(1, len(doc) + 1)
        selected = [page_number(page, len(doc), "scan") for page in selected]
        directory.mkdir()
        records = []
        for index in selected:
            page = doc[index - 1]
            image = page.get_pixmap(dpi=dpi, alpha=False)
            name = f"page-{index:03d}.png"
            image.save(directory / name)
            records.append({**page_geometry(page), "png": name, "pixels": [image.width, image.height]})
    output = directory / "scan.json"
    write_json(output, {"background_sha256": digest(background), "pages": records})
    return output


def validate(doc: pdf.Document, layout: dict[str, Any], *, approved: bool = False) -> None:
    if layout.get("schema_version") != 1 or not isinstance(layout.get("regions"), list) or not layout["regions"]:
        raise ValueError("layout: expected schema_version 1 and a nonempty regions array")
    if not isinstance(layout.get("keep_out", []), list):
        raise ValueError("layout: keep_out must be an array")
    used: dict[int, list[tuple[str, pdf.Rect]]] = defaultdict(list)
    ids: set[str] = set()
    for item in layout["regions"]:
        name = item["id"]
        if not isinstance(name, str) or not name.strip() or name in ids:
            raise ValueError(f"invalid or duplicate region id: {name!r}")
        ids.add(name)
        index = page_number(item["page"], len(doc), name)
        box = rect_mm(item["rect_mm"], name)
        check_on_page(box, doc[index - 1], name)
        for other, bounds in used[index]:
            if box.intersects(bounds):
                raise ValueError(f"{name}: placement region overlaps {other} on page {index}")
        used[index].append((name, box))
        if not approved and item.get("needs_review"):
            raise ValueError(f"{name} (page {index}): measurement needs review; correct the layout or use --approve after reviewing it")
    for item in layout.get("keep_out", []):
        index = page_number(item["page"], len(doc), "keep_out")
        check_on_page(rect_mm(item["rect_mm"], "keep_out"), doc[index - 1], "keep_out")
        if not approved and item.get("needs_review"):
            raise ValueError(f"keep_out on page {index}: measurement needs review")


def load_layout(background: Path, path: Path, *, approved: bool = False) -> dict[str, Any]:
    layout = read_object(path)
    if "background_sha256" in layout and layout["background_sha256"] != digest(background):
        raise ValueError("layout refers to a different background PDF")
    with pdf.open(background) as doc:
        validate(doc, layout, approved=approved)
    return layout


def _normal_rect(values: Any, page: pdf.Page, label: str) -> pdf.Rect:
    if not isinstance(values, list) or len(values) != 4:
        raise ValueError(f"{label}: expected four rect_norm coordinates")
    box = pdf.Rect(*(number(value, 0, 1, label) * (page.rect.width if i % 2 == 0 else page.rect.height)
                     for i, value in enumerate(values)))
    if box.is_empty:
        raise ValueError(f"{label}: empty or reversed rect_norm")
    return box


def _segments(page: pdf.Page) -> tuple[list[tuple[float, float, float]], list[tuple[float, float, float]]]:
    """Return vertical and horizontal strokes as (position, start, end) in visible-page points."""
    vertical: list[tuple[float, float, float]] = []
    horizontal: list[tuple[float, float, float]] = []
    matrix = page.rotation_matrix
    bounds = page.rect
    for drawing in page.get_drawings():
        if drawing["type"] == "f":
            continue
        for kind, *data in drawing["items"]:
            if kind == "l":
                lines = [(data[0] * matrix, data[1] * matrix)]
            elif kind in ("re", "qu"):
                shape = data[0]
                corners = [shape.tl, shape.tr, shape.br, shape.bl] if kind == "re" else [shape.ul, shape.ur, shape.lr, shape.ll]
                pts = [point * matrix for point in corners]
                lines = list(zip(pts, pts[1:] + pts[:1]))
            else:
                continue
            for a, b in lines:
                if abs(a.x - b.x) < 0.5 and 0 <= a.x <= bounds.width:
                    vertical.append((a.x, max(0, min(a.y, b.y)), min(bounds.height, max(a.y, b.y))))
                if abs(a.y - b.y) < 0.5 and 0 <= a.y <= bounds.height:
                    horizontal.append((a.y, max(0, min(a.x, b.x)), min(bounds.width, max(a.x, b.x))))
    return vertical, horizontal


class _Calibration:
    def __init__(self, page: pdf.Page):
        self.page = page
        self.lines = _segments(page)
        self.raster: np.ndarray | None = None

    def edge(self, axis: int, coord: float, start: float, end: float, radius: float) -> tuple[float, str]:
        required = 0.65 * (end - start)
        vector = [pos for pos, a, b in self.lines[axis]
                  if abs(pos - coord) <= radius and min(end, b) - max(start, a) >= required]
        if vector:
            return min(vector, key=lambda pos: abs(pos - coord)), "vector"
        # Search only within the model's uncertainty band, not the whole page.
        if self.raster is None:
            pix = self.page.get_pixmap(dpi=144, colorspace=pdf.csGRAY, alpha=False)
            self.raster = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width)
        pixels = self.raster.T if axis == 0 else self.raster
        full = (self.page.rect.width, self.page.rect.height)
        scale, cross_scale = pixels.shape[0] / full[axis], pixels.shape[1] / full[1 - axis]
        lo = max(1, math.ceil((coord - radius) * scale))
        hi = min(pixels.shape[0] - 1, math.floor((coord + radius) * scale) + 1)
        a, b = math.ceil(start * cross_scale), math.floor(end * cross_scale)
        if hi <= lo or b - a < 8:
            return coord, "unsnapped"
        sample = pixels[lo - 1:hi + 1, a:b].astype(np.int16)
        # A continuous locally dark stroke, not a solid dark box or scattered text.
        row_darkness = (sample < 225).mean(axis=1)
        # Group adjacent dark rows (a thick stroke is one candidate), then
        # require a lighter shoulder on both sides of the run.
        mask = row_darkness >= 0.68
        starts = np.flatnonzero(mask & ~np.r_[False, mask[:-1]])
        stops = np.flatnonzero(mask & ~np.r_[mask[1:], False])
        candidates = []
        for left, right in zip(starts, stops):
            if left > 0 and right < len(mask) - 1 and right - left <= 5:
                ink = sample[left:right + 1].min(axis=0)
                shoulder = np.minimum(sample[left - 1], sample[right + 1])
                if ((shoulder - ink) >= 18).mean() >= 0.6:
                    candidates.append((lo - 1 + (left + right) / 2 + 0.5) / scale)
        if candidates:
            return min(candidates, key=lambda pos: abs(pos - coord)), "raster"
        return coord, "unsnapped"

    def calibrate(self, box: pdf.Rect, edges: list[str], radius: float) -> tuple[pdf.Rect, dict[str, str]]:
        coords = list(box)
        methods = {}
        for name in edges:
            index = EDGES.index(name)
            axis = index % 2
            start, end = (box.y0, box.y1) if axis == 0 else (box.x0, box.x1)
            coords[index], methods[name] = self.edge(axis, coords[index], start, end, radius)
        snapped = pdf.Rect(coords)
        if snapped.is_empty:
            return box, dict.fromkeys(edges, "unsnapped")
        return snapped, methods


def measure(background: Path, observations: Path, directory: Path, radius_mm: float) -> Path:
    source = read_object(observations)
    radius = number(radius_mm, 0.1, 12, "search radius") * PT_PER_MM
    source_hash = digest(background)
    if "background_sha256" in source and source["background_sha256"] != source_hash:
        raise ValueError("observations refer to a different background PDF")
    output: dict[str, Any] = {"schema_version": 1, "background_sha256": source_hash}
    with pdf.open(background) as doc:
        output["pages"] = [page_geometry(page) for page in doc]
        cache: dict[int, _Calibration] = {}
        for key in ("regions", "keep_out"):
            items = source.get(key, [])
            if not isinstance(items, list):
                raise ValueError(f"observations: {key} must be an array")
            measured = []
            for item in items:
                name = item.get("id", key)
                index = page_number(item["page"], len(doc), name)
                page = doc[index - 1]
                box = _normal_rect(item["rect_norm"], page, name)
                edges = item.get("snap_edges", [])
                if not isinstance(edges, list) or any(edge not in EDGES for edge in edges) or len(set(edges)) != len(edges):
                    raise ValueError(f"{name}: snap_edges must contain distinct left/top/right/bottom labels")
                confidence = number(item["confidence"], 0, 1, f"{name} confidence")
                snapped, methods = box, {}
                if edges:
                    if index not in cache:
                        cache[index] = _Calibration(page)
                    snapped, methods = cache[index].calibrate(box, edges, radius)
                measured.append({**item, "rect_mm": [edge / PT_PER_MM for edge in snapped],
                                 "calibration": methods, "needs_review": confidence < MIN_CONFIDENCE
                                 or "unsnapped" in methods.values()})
            output[key] = measured
        validate(doc, output, approved=True)
    directory.mkdir()
    path = directory / "layout_spec.json"
    write_json(path, output)
    preview(background, output, directory)
    return path


def preview(background: Path, layout: dict[str, Any], directory: Path, dpi: int = 120) -> None:
    per_page: dict[int, list[tuple[dict[str, Any], str, str]]] = defaultdict(list)
    for index, item in enumerate(layout["regions"], 1):
        question = str(item.get("question", ""))
        label = f"IMG-{index:03d}" + (f" / {question}" if question and question.isascii() else "")
        per_page[item["page"]].append((item, label, "#b85b00" if item.get("needs_review") else "#087080"))
    for item in layout.get("keep_out", []):
        per_page[item["page"]].append((item, "KEEP OUT", "#aa2828"))
    with pdf.open(background) as doc:
        for index, boxes in per_page.items():
            page = doc[index - 1]
            pix = page.get_pixmap(dpi=dpi, alpha=False)
            image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            draw = ImageDraw.Draw(image)
            scale = (pix.width / page.rect.width, pix.height / page.rect.height)
            labels = []
            for item, label, color in boxes:
                x0, y0, x1, y1 = [round(value * scale[i % 2]) for i, value in enumerate(rect_mm(item["rect_mm"], label))]
                draw.rectangle((x0, y0, min(x1, pix.width - 1), min(y1, pix.height - 1)), outline=color, width=2)
                labels.append((item, label, color, x0, y0))
            for item, label, color, x0, y0 in labels:
                label = f"p{index} {label}" + (" ?" if item.get("needs_review") else "")
                _, _, width, height = draw.textbbox((0, 0), label)
                x, y = max(0, min(x0, pix.width - width - 6)), max(0, y0 - height - 6)
                draw.rectangle((x, y, x + width + 5, y + height + 5), fill=color)
                draw.text((x + 2, y + 1), label, fill="white")
            image.save(directory / f"preview-{index:03d}.png")
