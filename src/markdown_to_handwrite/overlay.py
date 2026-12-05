"""Compose a background PDF with versioned, individually replaceable PNG overlays."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import sys
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Iterator

import fitz as pdf
from PIL import Image

PT_PER_MM = 72 / 25.4
MANIFEST = "images_manifest.json"
BACKGROUND = "background.pdf"


def digest(path: Path) -> str:
    sha = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            sha.update(chunk)
    return sha.hexdigest()


def read_object(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a JSON object")
    return data


def save_manifest(workspace: Path, data: dict[str, Any]) -> None:
    with NamedTemporaryFile(dir=workspace, delete=False) as file:
        temp = Path(file.name)
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(workspace / MANIFEST)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def lock(workspace: Path) -> Iterator[None]:
    path = workspace / ".replace-lock"
    try:
        path.mkdir()
    except FileExistsError as exc:
        raise ValueError(f"workspace is busy: {path}") from exc
    try:
        yield
    finally:
        path.rmdir()


def rect_mm(values: Any, label: str) -> pdf.Rect:
    if not isinstance(values, list) or len(values) != 4 or any(
        type(value) not in (int, float) or not math.isfinite(value) for value in values
    ):
        raise ValueError(f"{label}: expected four finite rect_mm coordinates")
    rect = pdf.Rect(*(value * PT_PER_MM for value in values))
    if rect.is_empty or rect.is_infinite:
        raise ValueError(f"{label}: empty, reversed or infinite rect_mm")
    return rect


def page_number(value: Any, count: int, label: str) -> int:
    if type(value) is not int or not 1 <= value <= count:
        raise ValueError(f"{label}: page must be an integer between 1 and {count}")
    return value


def check_on_page(rect: pdf.Rect, page: pdf.Page, label: str) -> None:
    # Page dimensions may differ by a float32 rounding step after conversion.
    bounds = page.rect + (-0.001, -0.001, 0.001, 0.001)
    if not bounds.contains(rect):
        raise ValueError(f"{label}: rect_mm extends outside page {page.number + 1}")


def image_version(path: Path, name: str, revision: int, dpi: Any, seed: Any, render: Any) -> dict[str, Any]:
    if type(dpi) not in (int, float) or not math.isfinite(dpi) or dpi <= 0:
        raise ValueError(f"{name}: dpi must be positive and finite")
    if (seed is not None and type(seed) is not int) or not isinstance(render, dict):
        raise ValueError(f"{name}: expected an integer seed and an object for render")
    with Image.open(path) as image:
        if image.format != "PNG" or image.mode != "RGBA" or getattr(image, "n_frames", 1) != 1:
            raise ValueError(f"{name}: expected a single-frame RGBA PNG")
        alpha = image.getchannel("A")
        low, high = alpha.getextrema()
        if low != 0 or high == 0:
            raise ValueError(f"{name}: PNG must contain both fully transparent pixels and visible ink")
        return {
            "revision": revision,
            "png": path.relative_to(path.parent.parent).as_posix(),
            "pixels": list(image.size),
            "alpha_bbox_px": list(alpha.getbbox()),
            "dpi": dpi,
            "seed": seed,
            "render": render,
            "sha256": digest(path),
        }


def placement(item: dict[str, Any], keep_out: list[pdf.Rect]) -> pdf.Rect:
    region = rect_mm(item["rect_mm"], item["id"])
    version = item["versions"][-1]
    scale = 72 / version["dpi"]
    width, height = (size * scale for size in version["pixels"])
    if width > region.width + 0.001 or height > region.height + 0.001:
        raise ValueError(f"{item['id']}: PNG at {version['dpi']} dpi does not fit rect_mm")
    x0, y0, x1, y1 = version["alpha_bbox_px"]
    ink = pdf.Rect(region.x0 + x0 * scale, region.y0 + y0 * scale,
                   region.x0 + x1 * scale, region.y0 + y1 * scale)
    if any(ink.intersects(zone) for zone in keep_out):
        raise ValueError(f"{item['id']}: ink bounds intersect a keep_out rectangle")
    return pdf.Rect(region.x0, region.y0, region.x0 + width, region.y0 + height)


def compose(workspace: Path, data: dict[str, Any], output: Path) -> None:
    background = workspace / BACKGROUND
    if digest(background) != data["background_sha256"]:
        raise ValueError("background.pdf has changed since initialization")
    # Start from the original, so retired ink never survives in hidden PDF objects.
    with pdf.open(background) as doc:
        forbidden: dict[int, list[pdf.Rect]] = defaultdict(list)
        for zone in data["keep_out"]:
            page = doc[page_number(zone["page"], len(doc), "keep_out") - 1]
            rect = rect_mm(zone["rect_mm"], "keep_out")
            check_on_page(rect, page, "keep_out")
            forbidden[page.number].append(rect)
        regions: dict[int, list[pdf.Rect]] = defaultdict(list)
        for item in data["images"]:
            name = item["id"]
            page = doc[page_number(item["page"], len(doc), name) - 1]
            region = rect_mm(item["rect_mm"], name)
            check_on_page(region, page, name)
            if any(region.intersects(other) for other in regions[page.number]):
                raise ValueError(f"{name}: placement region overlaps another region")
            regions[page.number].append(region)
            target = placement(item, forbidden[page.number])
            version = item["versions"][-1]
            source = workspace / version["png"]
            if digest(source) != version["sha256"]:
                raise ValueError(f"{name}: source PNG does not match its recorded checksum")
            rotation = page.rotation
            unrotated = target * page.derotation_matrix
            # While rotated, PyMuPDF's insertion matrix omits the crop origin.
            # Insert with the full unrotated crop transform, restoring /Rotate.
            if rotation:
                page.set_rotation(0)
            try:
                page.insert_image(unrotated, filename=str(source), rotate=rotation)
            finally:
                if rotation:
                    page.set_rotation(rotation)
        doc.save(output, garbage=3, deflate=True)


def initialize(background: Path, layout: Path, workspace: Path, answers: Path | None) -> Path:
    spec = read_object(layout)
    if spec.get("schema_version") != 1 or not isinstance(spec.get("regions"), list) or not spec["regions"]:
        raise ValueError("layout: expected schema_version 1 and a nonempty regions array")
    keep_out = spec.get("keep_out", [])
    if not isinstance(keep_out, list):
        raise ValueError("layout: keep_out must be an array")
    workspace.mkdir()
    try:
        (workspace / "images").mkdir()
        shutil.copyfile(background, workspace / BACKGROUND)
        shutil.copyfile(layout, workspace / "layout_spec.json")
        data: dict[str, Any] = {
            "schema_version": 1,
            "background_sha256": digest(workspace / BACKGROUND),
            "answers_sha256": digest(answers) if answers else None,
            "keep_out": keep_out,
            "images": [],
            "pdf_revision": 1,
            "pdf": "answer-r01.pdf",
        }
        ids: set[str] = set()
        for number, region in enumerate(spec["regions"], 1):
            zone_id = region["id"]
            if not isinstance(zone_id, str) or not zone_id.strip() or zone_id in ids:
                raise ValueError(f"invalid or duplicate region id: {zone_id!r}")
            ids.add(zone_id)
            name = f"IMG-{number:03d}"
            target = workspace / "images" / f"{name}-r01.png"
            shutil.copyfile(layout.parent / region["png"], target)
            item = {
                "id": name,
                "region_id": zone_id,
                "question": region.get("question"),
                "page": region["page"],
                "rect_mm": region["rect_mm"],
                "versions": [image_version(target, name, 1, region.get("dpi", 300),
                                           region.get("seed"), region.get("render", {}))],
            }
            data["images"].append(item)
        output = workspace / data["pdf"]
        compose(workspace, data, output)
        save_manifest(workspace, data)
        return output
    except BaseException:
        shutil.rmtree(workspace)
        raise


def replace_image(workspace: Path, name: str, png: Path, dpi: float | None,
                  seed: int | None, render: dict[str, Any]) -> Path:
    if not re.fullmatch(r"IMG-[0-9]{3,}", name):
        raise ValueError(f"invalid image ID: {name}")
    with lock(workspace):
        data = read_object(workspace / MANIFEST)
        if data.get("schema_version") != 1:
            raise ValueError("unsupported manifest schema_version")
        item = next((item for item in data["images"] if item["id"] == name), None)
        if item is None:
            raise ValueError(f"unknown image ID: {name}")
        previous = item["versions"][-1]
        revision = previous["revision"] + 1
        target = workspace / "images" / f"{name}-r{revision:02d}.png"
        data["pdf_revision"] += 1
        data["pdf"] = f"answer-r{data['pdf_revision']:02d}.pdf"
        output = workspace / data["pdf"]
        if target.exists() or output.exists():
            raise ValueError("next revision already exists; inspect the workspace before retrying")
        try:
            shutil.copyfile(png, target)
            item["versions"].append(image_version(target, name, revision,
                                                   previous["dpi"] if dpi is None else dpi, seed, render))
            compose(workspace, data, output)
            save_manifest(workspace, data)
        except BaseException:
            target.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
            raise
        return output


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="compose a new workspace and assign image IDs")
    init.add_argument("background", type=Path)
    init.add_argument("layout", type=Path)
    init.add_argument("workspace", type=Path, help="must not exist")
    init.add_argument("--answers", type=Path, help="source Markdown, recorded by checksum")
    replace = commands.add_parser("replace", help="compose a new revision with one PNG replaced")
    replace.add_argument("workspace", type=Path)
    replace.add_argument("id", help="existing image ID, e.g. IMG-003")
    replace.add_argument("png", type=Path)
    replace.add_argument("--dpi", type=float, help="defaults to the prior image's dpi")
    replace.add_argument("--seed", type=int)
    replace.add_argument("--render", type=Path, help="JSON object with rendering parameters")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            output = initialize(args.background, args.layout, args.workspace, args.answers)
        else:
            output = replace_image(args.workspace, args.id, args.png, args.dpi, args.seed,
                                   read_object(args.render) if args.render else {})
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        print(f"overlay: {exc}", file=sys.stderr)
        return 1
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
