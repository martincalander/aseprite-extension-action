from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPOSITORY_ROOT / "scripts" / "build_extension.py"
SPEC = importlib.util.spec_from_file_location("build_extension", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
build_extension = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = build_extension
SPEC.loader.exec_module(build_extension)


class PackagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.temp = Path(self.temporary_directory.name)
        self.package_root = self.temp / "extension"
        shutil.copytree(
            REPOSITORY_ROOT / "tests" / "fixtures" / "minimal",
            self.package_root,
        )

    def build(self, output_name: str = "output", **kwargs):
        return build_extension.build_package(
            package_root=self.package_root,
            output_directory=self.temp / output_name,
            source_mode="workspace",
            **kwargs,
        )

    def manifest(self) -> dict:
        return json.loads((self.package_root / "package.json").read_text())

    def write_manifest(self, manifest: dict) -> None:
        (self.package_root / "package.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

    def test_deterministic_package_and_checksum(self) -> None:
        os.chmod(self.package_root / "main.lua", 0o755)

        first = self.build("first")
        second = self.build("second")

        self.assertEqual(first.sha256, second.sha256)
        self.assertEqual(first.asset_path.read_bytes(), second.asset_path.read_bytes())
        self.assertEqual(first.asset_name, "example-extension-1.2.3.aseprite-extension")
        self.assertEqual(first.display_name, "Example Extension")
        self.assertEqual(
            hashlib.sha256(first.asset_path.read_bytes()).hexdigest(), first.sha256
        )
        self.assertEqual(
            first.checksum_path.read_text(encoding="utf-8"),
            f"{first.sha256}  {first.asset_name}\n",
        )

        with zipfile.ZipFile(first.asset_path) as archive:
            self.assertEqual(
                archive.namelist(), ["README.md", "main.lua", "package.json"]
            )
            for info in archive.infolist():
                self.assertEqual(info.date_time, build_extension.FIXED_ZIP_TIME)
                self.assertFalse(info.flag_bits & 0x1)
                self.assertEqual(info.compress_type, zipfile.ZIP_STORED)
            modes = {
                info.filename: (info.external_attr >> 16) & 0o777
                for info in archive.infolist()
            }
            self.assertEqual(modes["main.lua"], 0o755)
            self.assertEqual(modes["package.json"], 0o644)

    def test_builtin_hygiene_excludes_generated_and_personal_files(self) -> None:
        (self.package_root / ".github" / "workflows").mkdir(parents=True)
        (self.package_root / ".github" / "workflows" / "ci.yml").write_text("x")
        (self.package_root / ".gitignore").write_text("dist/\n")
        (self.package_root / ".DS_Store").write_bytes(b"metadata")
        (self.package_root / "__pref.lua").write_text("return {}")
        (self.package_root / ".aem-state").write_text("state")
        (self.package_root / "old.aseprite-extension").write_bytes(b"zip")
        (self.package_root / "nested" / ".github").mkdir(parents=True)
        (self.package_root / "nested" / ".github" / "state").write_text("state")
        (self.package_root / "dist").mkdir()
        (self.package_root / "dist" / "generated.zip").write_bytes(b"zip")

        result = self.build()

        with zipfile.ZipFile(result.asset_path) as archive:
            names = set(archive.namelist())
        self.assertEqual(names, {"README.md", "main.lua", "package.json"})

    def test_custom_ignore_supports_reinclusion(self) -> None:
        notes = self.package_root / "notes"
        notes.mkdir()
        (notes / "drop.txt").write_text("drop")
        (notes / "keep.txt").write_text("keep")
        (self.package_root / ".aseprite-extension-ignore").write_text(
            "notes/*.txt\n!notes/keep.txt\n", encoding="utf-8"
        )

        result = self.build()

        with zipfile.ZipFile(result.asset_path) as archive:
            names = set(archive.namelist())
        self.assertNotIn("notes/drop.txt", names)
        self.assertIn("notes/keep.txt", names)
        self.assertNotIn(".aseprite-extension-ignore", names)

    def test_missing_contribution_is_rejected(self) -> None:
        (self.package_root / "main.lua").unlink()
        with self.assertRaisesRegex(
            build_extension.PackageError, "contribution file is missing"
        ):
            self.build()

    def test_traversing_contribution_is_rejected(self) -> None:
        manifest = self.manifest()
        manifest["contributes"]["scripts"][0]["path"] = "../main.lua"
        self.write_manifest(manifest)
        with self.assertRaisesRegex(build_extension.PackageError, "unsafe contribution"):
            self.build()

    def test_nested_manifest_is_rejected(self) -> None:
        nested = self.package_root / "nested"
        nested.mkdir()
        (nested / "package.json").write_text("{}")
        with self.assertRaisesRegex(build_extension.PackageError, "nested or duplicate"):
            self.build()

    def test_duplicate_json_keys_are_rejected(self) -> None:
        (self.package_root / "package.json").write_text(
            """{
  "name": "example-extension",
  "name": "shadowed-extension",
  "displayName": "Example Extension",
  "version": "1.2.3",
  "publisher": "example",
  "license": "MIT",
  "contributes": {"scripts": [{"path": "./main.lua"}]}
}
""",
            encoding="utf-8",
        )
        with self.assertRaisesRegex(build_extension.PackageError, "duplicate key"):
            self.build()

    def test_nonstandard_json_constants_are_rejected(self) -> None:
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant):
                (self.package_root / "package.json").write_text(
                    """{
  "name": "example-extension",
  "displayName": "Example Extension",
  "version": "1.2.3",
  "publisher": "example",
  "license": "MIT",
  "contributes": {"scripts": [{"path": "./main.lua"}]},
  "invalid": %s
}
"""
                    % constant,
                    encoding="utf-8",
                )
                with self.assertRaisesRegex(
                    build_extension.PackageError, "non-standard numeric constant"
                ):
                    self.build(constant.replace("-", "negative-"))

    def test_root_contribution_path_packages_root_payload(self) -> None:
        manifest = self.manifest()
        manifest["contributes"] = {"themes": [{"path": "."}]}
        self.write_manifest(manifest)

        result = self.build()

        with zipfile.ZipFile(result.asset_path) as archive:
            self.assertIn("main.lua", archive.namelist())

    def test_root_contribution_requires_payload(self) -> None:
        manifest = self.manifest()
        manifest["contributes"] = {"themes": [{"path": "./"}]}
        self.write_manifest(manifest)
        (self.package_root / "main.lua").unlink()
        (self.package_root / "README.md").unlink()
        with self.assertRaisesRegex(build_extension.PackageError, "payload file"):
            self.build()

    def test_invalid_manifest_fields_are_rejected(self) -> None:
        cases = (
            ("name", "Not Portable", "lowercase letters"),
            ("displayName", "", "non-empty string"),
            ("version", "1.2", "SemVer"),
            ("publisher", [], "non-empty string"),
            ("license", " ", "non-empty string"),
        )
        original = self.manifest()
        for key, value, message in cases:
            with self.subTest(field=key):
                manifest = dict(original)
                manifest[key] = value
                self.write_manifest(manifest)
                with self.assertRaisesRegex(build_extension.PackageError, message):
                    self.build(key)

    def test_size_limits_are_enforced(self) -> None:
        with self.assertRaisesRegex(build_extension.PackageError, "too large"):
            self.build(max_file_bytes=10)
        with self.assertRaisesRegex(build_extension.PackageError, "too many files"):
            self.build(max_files=2)

    @unittest.skipUnless(hasattr(os, "symlink"), "symbolic links unavailable")
    def test_symlink_is_rejected(self) -> None:
        os.symlink(self.package_root / "main.lua", self.package_root / "linked.lua")
        with self.assertRaisesRegex(build_extension.PackageError, "symbolic links"):
            self.build()

    def test_case_colliding_paths_are_rejected(self) -> None:
        source = self.package_root / "main.lua"
        files = [
            build_extension.SourceFile("Scripts/Main.lua", source, 0o644),
            build_extension.SourceFile("scripts/main.lua", source, 0o644),
        ]
        with self.assertRaisesRegex(build_extension.PackageError, "colliding"):
            build_extension._validate_archive_paths(files)

    def test_nonportable_paths_are_rejected(self) -> None:
        source = self.package_root / "main.lua"
        for archive_path in ("../main.lua", "C:/main.lua", "scripts/CON.lua"):
            with self.subTest(path=archive_path):
                with self.assertRaises(build_extension.PackageError):
                    build_extension._validate_archive_paths(
                        [build_extension.SourceFile(archive_path, source, 0o644)]
                    )

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_git_mode_includes_only_tracked_files(self) -> None:
        os.chmod(self.package_root / "main.lua", 0o755)
        subprocess.run(
            ["git", "init", "-b", "main", str(self.package_root)], check=True,
            stdout=subprocess.DEVNULL,
        )
        subprocess.run(
            ["git", "-C", str(self.package_root), "add", "."], check=True
        )
        (self.package_root / "untracked-secret.txt").write_text("secret")

        result = build_extension.build_package(
            self.package_root, self.temp / "git-output", source_mode="git"
        )

        self.assertEqual(result.source_mode, "git")
        with zipfile.ZipFile(result.asset_path) as archive:
            self.assertNotIn("untracked-secret.txt", archive.namelist())
            self.assertIn("main.lua", archive.namelist())
            main_info = archive.getinfo("main.lua")
            self.assertEqual((main_info.external_attr >> 16) & 0o777, 0o755)

    def test_git_mode_requires_repository(self) -> None:
        with self.assertRaisesRegex(build_extension.PackageError, "not in a Git"):
            build_extension.build_package(
                self.package_root, self.temp / "git-output", source_mode="git"
            )

    def test_cli_writes_expected_github_outputs(self) -> None:
        github_output = self.temp / "github-output.txt"
        environment = os.environ.copy()
        environment["GITHUB_OUTPUT"] = str(github_output)
        result = subprocess.run(
            [
                sys.executable,
                str(MODULE_PATH),
                "--package-root",
                str(self.package_root),
                "--output-directory",
                str(self.temp / "cli-output"),
                "--source-mode",
                "workspace",
            ],
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=environment,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        outputs = dict(
            line.split("=", 1)
            for line in github_output.read_text(encoding="utf-8").splitlines()
        )
        self.assertEqual(outputs["asset-name"], "example-extension-1.2.3.aseprite-extension")
        self.assertEqual(outputs["package-name"], "example-extension")
        self.assertEqual(outputs["display-name"], "Example Extension")
        self.assertEqual(outputs["version"], "1.2.3")
        self.assertEqual(len(outputs["sha256"]), 64)
        self.assertTrue(Path(outputs["asset-path"]).is_file())
        self.assertTrue(Path(outputs["checksum-path"]).is_file())


if __name__ == "__main__":
    unittest.main()
