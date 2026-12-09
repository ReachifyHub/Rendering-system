import json
import shutil
import subprocess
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

    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise the renderer helper")
    def test_installed_browser_skips_runtime_download_and_missing_browser_fails(self):
        helper = Path(__file__).resolve().parents[1] / "renderer" / "remotion-render.cjs"
        script = r"""
const assert = require('node:assert/strict');
const { ensurePreinstalledBrowser } = require(process.argv[1]);
(async () => {
  let downloadCallbackCalls = 0;
  const installed = await ensurePreinstalledBrowser(async (options) => {
    assert.equal(options.chromeMode, 'headless-shell');
    return {path: '/image-cache/chrome-headless-shell'};
  }, 'headless-shell', {expectedVersion: '4.0.497', projectVersion: '4.0.497'});
  assert.equal(installed.path, '/image-cache/chrome-headless-shell');

  await assert.rejects(ensurePreinstalledBrowser(async (options) => {
    downloadCallbackCalls += 1;
    return options.onBrowserDownload();
  }, 'headless-shell', {expectedVersion: '4.0.497', projectVersion: '4.0.497'}),
  /runtime browser downloads are disabled/i);
  assert.equal(downloadCallbackCalls, 1);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            ["node", "-e", script, str(helper)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ModalArchitectureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.project_root = Path(__file__).resolve().parents[1]
        cls.modal_source = (cls.project_root / "modal_app.py").read_text("utf-8")

    def test_jobs_run_as_modal_functions_not_sandboxes(self):
        self.assertIn("image=renderer_image", self.modal_source)
        self.assertNotIn("modal.Sandbox.create", self.modal_source)
        self.assertNotIn("modal.Sandbox.from_id", self.modal_source)

    def test_renderer_directory_is_baked_and_checked_during_image_build(self):
        self.assertIn('remote_path="/opt/urc/renderer"', self.modal_source)
        self.assertIn('modal.Image.from_registry("node:22-bookworm", add_python="3.12")', self.modal_source)
        self.assertIn("copy=True", self.modal_source)
        self.assertNotIn("/root/renderer/runner.py", self.modal_source)
        self.assertNotIn('"/opt/urc/runner.py"', self.modal_source)
        self.assertIn("test -s /opt/urc/renderer/runner.py", self.modal_source)
        self.assertIn("test -s /opt/urc/renderer/remotion-render.cjs", self.modal_source)

    def test_image_preinstalls_and_verifies_both_remotion_browser_modes(self):
        self.assertIn("npx --no-install remotion browser ensure --chrome-mode=headless-shell", self.modal_source)
        self.assertIn("npx --no-install remotion browser ensure --chrome-mode=chrome-for-testing", self.modal_source)
        self.assertIn("verify-browser.cjs headless-shell", self.modal_source)
        self.assertIn("verify-browser.cjs chrome-for-testing", self.modal_source)

    def test_gpu_function_variant_keeps_persistent_volume_mounted(self):
        self.assertIn('with_options(gpu=gpu_type or "T4", volumes={"/data": store})', self.modal_source)


if __name__ == "__main__":
    unittest.main()
