import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import fitz
import numpy as np
from PIL import Image, ImageDraw


class RegionsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.background = self.root / "background.pdf"
        self.layout = self.root / "layout.json"
        self.answers = self.root / "answers.md"
        self.job = self.root / "job"
        self.config = self.root / "style.json"
        with fitz.open() as doc:
            page = doc.new_page(width=300, height=200)
            page.draw_rect(fitz.Rect(34, 32, 267, 178), color=(0, 0, 0))
            page.insert_text((40, 24), "Q1 vector")
            page = doc.new_page(width=300, height=200)
            raster = Image.new("RGB", (600, 400), "white")
            ImageDraw.Draw(raster).rectangle((68, 64, 533, 355), outline="black", width=3)
            image = self.root / "raster.png"
            raster.save(image)
            page.insert_image(page.rect, filename=str(image))
            doc.save(self.background)
        self.write(self.config, {"page": {"dpi": 100}, "handwriting": {"body_font_pt": 11, "math_font_pt": 11}})
        self.spec = {"schema_version": 1, "regions": [
            {"id": "q1", "page": 1, "question": "1", "rect_mm": [13, 13, 68, 55]},
            {"id": "q2", "page": 2, "question": "2", "rect_mm": [13, 13, 68, 55]},
        ]}
        self.write(self.layout, self.spec)
        self.answers.write_text("## 1\n\nFirst answer $x=2$.\n\n订正：\n\n$$\nx=3\n$$\n\n## 2\n\nSecond answer.\n", encoding="utf-8")

    def write(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def cli(self, *args, success=True):
        run = subprocess.run([sys.executable, "-m", "markdown_to_handwrite.region_render", *map(str, args)],
                             capture_output=True, text=True)
        self.assertEqual(run.returncode, 0 if success else 1, run.stderr)
        return run.stdout.strip() if success else run.stderr

    def render(self, *args, success=True):
        return self.cli("render", self.background, self.layout, self.answers, self.job,
                        "--config", self.config, *args, success=success)

    def test_scan_measure_vector_and_scanned_edges_and_review_preview(self):
        scan = Path(self.cli("scan", self.background, self.root / "scan", "--pages", 2, 1, 1))
        capture = json.loads(scan.read_text())
        self.assertEqual([p["page"] for p in capture["pages"]], [1, 2])
        observation = self.root / "observation.json"
        self.write(observation, {"background_sha256": capture["background_sha256"], "regions": [
            {"id": f"q{i}", "page": i, "question": str(i), "rect_norm": [.12, .17, .88, .88],
             "snap_edges": ["left", "top", "right", "bottom"], "confidence": .95 if i == 1 else .6}
            for i in (1, 2)
        ]})
        measured = self.root / "measured"
        result = self.cli("measure", self.background, observation, measured)
        spec = json.loads(Path(result).read_text())
        for index, (region, method) in enumerate(zip(spec["regions"], ("vector", "raster")), 1):
            self.assertEqual(set(region["calibration"].values()), {method})
            np.testing.assert_allclose(np.array(region["rect_mm"]) * 72 / 25.4, [34, 32, 267, 178], atol=2)
            self.assertTrue((measured / f"preview-{index:03d}.png").exists())
        self.assertFalse(spec["regions"][0]["needs_review"])
        self.assertTrue(spec["regions"][1]["needs_review"])
        self.layout = Path(result)
        self.assertIn("needs review", self.render(success=False))
        self.assertTrue(Path(self.render("--approve")).is_file())

    def test_offline_render_and_markdown_revision_only_replace_one_region(self):
        self.cli("preview", self.background, self.layout, self.root / "preview")
        original = Path(self.render())
        manifest = self.job / "images_manifest.json"
        before = json.loads(manifest.read_bytes())
        with fitz.open(original) as doc:
            self.assertIn("Q1 vector", doc[0].get_text())
        first, second = before["images"]
        first_image = self.job / first["versions"][0]["png"]
        unchanged = self.job / second["versions"][0]["png"]
        prior = unchanged.read_bytes()
        with Image.open(first_image) as image:
            self.assertEqual(image.mode, "RGBA")
            r, g, b, a = np.moveaxis(np.asarray(image).astype(int), -1, 0)
            self.assertTrue(np.any(a == 0))
            self.assertTrue(np.any((a > 180) & (r > b + 80)))
            self.assertTrue(np.any((a > 180) & (b > r)))
        fragment = self.root / "fragment.md"
        fragment.write_text("Updated only $x=7$.\n", encoding="utf-8")
        revised = Path(self.cli("rerender", self.job, "IMG-001", fragment))
        after = json.loads(manifest.read_bytes())
        self.assertEqual(after["images"][1], second)
        self.assertEqual(unchanged.read_bytes(), prior)
        self.assertEqual(after["images"][0]["versions"][0], first["versions"][0])
        with fitz.open(original) as old, fitz.open(revised) as new:
            self.assertEqual(old[1].get_pixmap().samples, new[1].get_pixmap().samples)
            self.assertNotEqual(old[0].get_pixmap().samples, new[0].get_pixmap().samples)

    def test_overflow_or_missing_answers_leave_no_partial_job(self):
        self.spec["regions"][0]["rect_mm"] = [13, 13, 68, 21]
        self.write(self.layout, self.spec)
        self.assertIn("q1 (page 1): content needs", self.render(success=False))
        self.spec["regions"].pop()
        self.write(self.layout, self.spec)
        self.assertIn("question 2: answer blocks are missing", self.render(success=False))
        self.assertFalse(self.job.exists())

    def test_split_region_preserves_correction_and_rejects_overlaps(self):
        first = self.spec["regions"][0]
        first["blocks"] = [1, 2]
        self.spec["regions"].append({**first, "id": "q1-next", "rect_mm": [69, 13, 91, 42], "blocks": [2, 3]})
        self.write(self.layout, self.spec)
        self.assertIn("ranges overlap", self.render(success=False))
        self.spec["regions"][-1]["blocks"] = [3, 3]
        self.write(self.layout, self.spec)
        self.render()
        with Image.open(self.job / "images/IMG-003-r01.png") as image:
            r, _, b, a = np.moveaxis(np.asarray(image).astype(int), -1, 0)
            self.assertTrue(np.any((a > 180) & (r > b + 80)))
