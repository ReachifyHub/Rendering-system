import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from renderer import runner


class RunnerSafetyTests(unittest.TestCase):
    def test_safe_extract_flattens_single_project_folder(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "project.zip"
            destination = root / "extracted"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("animation/package.json", '{"dependencies":{"remotion":"4.0.0"}}')
                archive.writestr("animation/src/index.ts", "// entrypoint")
            runner.safe_extract_zip(archive_path, destination)
            self.assertTrue((destination / "package.json").is_file())
            self.assertTrue((destination / "src" / "index.ts").is_file())

    def test_safe_extract_rejects_parent_directory_traversal(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive_path = root / "unsafe.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../../outside.txt", "not safe")
            with self.assertRaisesRegex(RuntimeError, "unsafe path"):
                runner.safe_extract_zip(archive_path, root / "extracted")
            self.assertFalse((root.parent / "outside.txt").exists())

    def test_project_config_must_be_json_object(self):
        old_root = runner.PROJECT_ROOT
        try:
            with tempfile.TemporaryDirectory() as temp:
                runner.PROJECT_ROOT = Path(temp)
                (runner.PROJECT_ROOT / "render.config.json").write_text(json.dumps(["not", "an", "object"]))
                with self.assertRaisesRegex(RuntimeError, "must contain a JSON object"):
                    runner.load_project_config()
        finally:
            runner.PROJECT_ROOT = old_root

    def test_non_remotion_project_is_rejected(self):
        old_root = runner.PROJECT_ROOT
        try:
            with tempfile.TemporaryDirectory() as temp:
                runner.PROJECT_ROOT = Path(temp)
                (runner.PROJECT_ROOT / "package.json").write_text(json.dumps({"dependencies": {"three": "0.1.0"}}))
                with self.assertRaisesRegex(RuntimeError, "does not declare the Remotion framework"):
                    runner.validate_remotion_project()
        finally:
            runner.PROJECT_ROOT = old_root


if __name__ == "__main__":
    unittest.main()
