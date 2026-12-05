import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fitz
from PIL import Image, ImageDraw


class OverlayTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.background = self.root / "sheet.pdf"
        self.layout = self.root / "layout.json"
        self.workspace = self.root / "job"
        with fitz.open() as doc:
            page = doc.new_page(width=220, height=180)
            page.draw_rect(page.rect, color=None, fill=(0, 1, 0))
            page.insert_text((8, 20), "Original vector text")
            page = doc.new_page(width=260, height=200)
            page.draw_rect(page.rect, color=None, fill=(0, 1, 0))
            page.set_cropbox(fitz.Rect(30, 20, 230, 170))
            page.set_rotation(90)
            doc.save(self.background)
        self.png("a.png", (255, 0, 0, 255))
        self.png("b.png", (0, 0, 255, 255))
        self.spec = {
            "schema_version": 1,
            "regions": [
                {"id": "left", "question": "1", "page": 1, "rect_mm": [10, 15, 30, 35], "png": "a.png", "dpi": 72},
                {"id": "right", "question": "2", "page": 2, "rect_mm": [10, 15, 30, 35], "png": "b.png", "dpi": 72},
            ],
        }
        self.save_layout()

    def png(self, name, color, size=(30, 20)):
        image = Image.new("RGBA", size)
        draw = ImageDraw.Draw(image)
        draw.rectangle((3, 4, 10, 8), fill=color)
        draw.rectangle((11, 4, 13, 8), fill=(*color[:3], 128))
        path = self.root / name
        image.save(path)
        return path

    def save_layout(self):
        self.layout.write_text(json.dumps(self.spec), encoding="utf-8")

    def cli(self, *args, success=True):
        run = subprocess.run([sys.executable, "-m", "markdown_to_handwrite.overlay", *map(str, args)],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0 if success else 1, run.stderr)
        return run.stdout.strip() if success else run.stderr

    def initialize(self):
        return Path(self.cli("init", self.background, self.layout, self.workspace))

    def rgb(self, page, dx, dy):
        return page.get_pixmap().pixel(round(10 * 72 / 25.4) + dx, round(15 * 72 / 25.4) + dy)

    def test_preserves_vector_background_alpha_and_rotated_crop_alignment(self):
        output = self.initialize()
        with fitz.open(output) as doc:
            self.assertIn("Original vector text", doc[0].get_text())
            self.assertEqual(doc[1].rotation, 90)
            self.assertEqual(doc[1].cropbox, fitz.Rect(30, 20, 230, 170))
            for page, color in zip(doc, ((255, 0, 0), (0, 0, 255))):
                self.assertEqual(self.rgb(page, 6, 6), color)
                self.assertEqual(self.rgb(page, 1, 1), (0, 255, 0))
                self.assertEqual(self.rgb(page, 6, 12), (0, 255, 0))
                mixed = self.rgb(page, 12, 6)
                self.assertTrue(115 < mixed[1] < 141, mixed)
                self.assertTrue(115 < mixed[color.index(255)] < 141, mixed)

    def test_replace_only_one_image_preserves_old_revisions_and_other_page(self):
        original = self.initialize()
        manifest = self.workspace / "images_manifest.json"
        before = json.loads(manifest.read_bytes())
        untouched = self.workspace / before["images"][1]["versions"][0]["png"]
        original_bytes, untouched_bytes = original.read_bytes(), untouched.read_bytes()
        replacement = self.png("replacement.png", (255, 255, 0, 255))
        result = Path(self.cli("replace", self.workspace, "IMG-001", replacement, "--seed", 42))
        after = json.loads(manifest.read_bytes())
        self.assertEqual(after["images"][1], before["images"][1])
        self.assertEqual(untouched.read_bytes(), untouched_bytes)
        self.assertEqual(original.read_bytes(), original_bytes)
        versions = after["images"][0]["versions"]
        self.assertEqual(versions[0], before["images"][0]["versions"][0])
        self.assertEqual((self.workspace / versions[0]["png"]).read_bytes(), (self.root / "a.png").read_bytes())
        self.assertEqual(versions[1]["seed"], 42)
        self.assertEqual(result.name, after["pdf"])
        with fitz.open(original) as old, fitz.open(result) as new:
            self.assertEqual(self.rgb(new[0], 6, 6), (255, 255, 0))
            self.assertEqual(len(new[0].get_images()), 1)
            self.assertEqual(old[1].get_pixmap().samples, new[1].get_pixmap().samples)

    def test_invalid_replacement_does_not_publish_revision(self):
        self.initialize()
        manifest = self.workspace / "images_manifest.json"
        before = manifest.read_bytes()
        opaque = self.root / "opaque.png"
        Image.new("RGBA", (30, 20), (255, 255, 255, 255)).save(opaque)
        large = self.png("large.png", (255, 0, 0, 255), (100, 100))
        for name, path, error in [("IMG-999", large, "unknown image ID"), ("IMG-001", opaque, "transparent"),
                                  ("IMG-001", large, "does not fit")]:
            self.assertIn(error, self.cli("replace", self.workspace, name, path, success=False))
        self.assertEqual(manifest.read_bytes(), before)
        self.assertFalse(list(self.workspace.rglob("*-r02.*")))

    def test_rejects_off_page_overlap_and_protected_ink(self):
        zone = self.spec["regions"][0]
        original = zone["rect_mm"]
        zone["rect_mm"] = [10, 15, 200, 400]
        self.save_layout()
        self.assertIn("outside page", self.cli("init", self.background, self.layout, self.workspace, success=False))
        zone["rect_mm"] = original
        self.spec["regions"].append({**zone, "id": "overlaps"})
        self.save_layout()
        self.assertIn("overlaps", self.cli("init", self.background, self.layout, self.workspace, success=False))
        self.spec["regions"].pop()
        self.spec["keep_out"] = [{"page": 1, "rect_mm": [11, 16, 15, 19]}]
        self.save_layout()
        self.assertIn("keep_out", self.cli("init", self.background, self.layout, self.workspace, success=False))
        self.assertFalse(self.workspace.exists())
