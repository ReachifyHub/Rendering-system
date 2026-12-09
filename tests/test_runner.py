import importlib.util
import unittest
from pathlib import Path

RUNNER = Path(__file__).parents[1] / "renderer" / "runner.py"
spec = importlib.util.spec_from_file_location("urc_runner", RUNNER)
runner = importlib.util.module_from_spec(spec)
assert spec.loader
spec.loader.exec_module(runner)

class RunnerTests(unittest.TestCase):
    def test_browser_paths_are_image_local(self):
        self.assertEqual(runner.REMOTION_VERSION, "4.0.540")
        self.assertTrue(str(RUNNER).endswith("renderer/runner.py"))

    def test_browser_is_preinstalled_and_runtime_download_is_not_requested(self):
        modal_source = (RUNNER.parents[1] / "modal_app.py").read_text("utf-8")
        js_source = (RUNNER.parent / "remotion-render.cjs").read_text("utf-8")
        self.assertIn("public.ecr.aws/docker/library/node:22-bookworm-slim", modal_source)
        self.assertIn("browser ensure --chrome-mode=headless-shell", modal_source)
        self.assertIn("browser ensure --chrome-mode=chrome-for-testing", modal_source)
        self.assertIn(".remotion/chrome-headless-shell/", modal_source)
        self.assertIn(".remotion/chrome-for-testing", modal_source)

        self.assertNotIn("node_modules/.remotion", modal_source)
        self.assertIn("URC_CHROME_EXECUTABLE", js_source)
        self.assertNotIn("ensureBrowser(", js_source)

    def test_zip_rejects_traversal(self):
        import tempfile, zipfile
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "bad.zip"
            with zipfile.ZipFile(archive, "w") as z:
                z.writestr("../escape.txt", "bad")
            with self.assertRaises(RuntimeError):
                runner.safe_extract(archive, Path(tmp) / "out")

if __name__ == "__main__":
    unittest.main()
