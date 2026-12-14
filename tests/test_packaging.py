# SPDX-License-Identifier: GPL-3.0-only
"""The downloads and the Docker image must carry every program file the dashboard imports."""

import ast
import hashlib
from importlib import metadata
import re
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import support
import build_release

ROOT = support.ROOT
# Leaflet 1.9.4 exactly as published on npm (leaflet-1.9.4.tgz, package/dist/ and package/LICENSE).
MAP_LIBRARY = {
    "vendor/leaflet/leaflet.js": "db49d009c841f5ca34a888c96511ae936fd9f5533e90d8b2c4d57596f4e5641a",
    "vendor/leaflet/leaflet.css": "a7837102824184820dfa198d1ebcd109ff6d0ff9a2672a074b9a1b4d147d04c6",
    "vendor/leaflet/LICENSE": "53e8dc25862014e4324741ca18fbe3611e11d42ef69f59f86ea8c5389647d4cb",
}


def program_files(name, found=None):
    """Follow imports from one program file to every program file in this folder that it needs."""
    found = set() if found is None else found
    if name in found:
        return found
    found.add(name)
    for node in ast.walk(ast.parse((ROOT / name).read_bytes())):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            modules = [node.module]
        else:
            continue
        for module in modules:
            filename = module.partition(".")[0] + ".py"
            if (ROOT / filename).is_file():
                program_files(filename, found)
    return found


def imported_modules(names):
    """Top-level module names that these program files import."""
    modules = set()
    for name in names:
        for node in ast.walk(ast.parse((ROOT / name).read_bytes())):
            if isinstance(node, ast.Import):
                modules.update(alias.name.partition(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.partition(".")[0])
    return modules


def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def direct_requirements():
    names = set()
    for line in (ROOT / "requirements.in").read_text("utf-8").splitlines():
        line = line.partition("#")[0].strip()
        if line:
            names.add(normalized(re.split(r"[\s\[;<>=!~]", line, maxsplit=1)[0]))
    return names


def docker_copies():
    dockerfile = (ROOT / "Dockerfile").read_text("utf-8").replace("\\\n", " ")
    copied = set()
    for line in re.findall(r"^COPY\s+(.+)$", dockerfile, re.MULTILINE):
        copied.update(line.split()[:-1])
    return copied


class PackagingTest(unittest.TestCase):
    def test_all_release_archives_contain_the_offline_guide(self):
        with (
            TemporaryDirectory() as temporary,
            patch.object(build_release, "add_windows_runtime"),
            patch.object(build_release, "add_standalone_runtime"),
            patch.object(build_release, "add_upstream_sources"),
        ):
            for target, (_, extension, _) in build_release.RELEASE_TARGETS.items():
                with self.subTest(target=target):
                    archive = Path(temporary) / (target + extension)
                    build_release.build(target, archive)
                    name = f"{build_release.PACKAGE_NAME}/User Guide.html"
                    if extension == ".zip":
                        with ZipFile(archive) as package:
                            html = package.read(name)
                    else:
                        with tarfile.open(archive) as package:
                            html = package.extractfile(name).read()
                    self.assertIn(b'<a href="#operator-mode">Operator Mode</a>', html)
                    self.assertIn(b'<h2 id="operator-mode">Operator Mode</h2>', html)
                    self.assertIn(b"<table>", html)
                    self.assertNotIn(b'href="README.md"', html)

    def test_downloads_include_every_program_file(self):
        needed = program_files("bridge.py") | program_files("dashboard_launcher.py") | program_files("build_release.py")
        self.assertLessEqual({"channel_library.py", "meshcore_ble.py", "meshcore_contacts.py"}, needed)
        self.assertLessEqual(needed | {"index.html", "VERSION", "LICENSE"}, set(build_release.COMMON_FILES))

    def test_listed_files_exist(self):
        for name in build_release.COMMON_FILES + sum(build_release.LAUNCHERS.values(), ()):
            self.assertTrue((ROOT / name).is_file(), name)
        self.assertFalse((ROOT / "build_windows_zip.py").exists(), "build_release.py replaced build_windows_zip.py.")

    def test_requirements_in_names_every_package_the_dashboard_imports(self):
        files = program_files("bridge.py") | program_files("dashboard_launcher.py")
        listed = direct_requirements()
        providers = metadata.packages_distributions()
        third_party = {
            module for module in imported_modules(files)
            if module not in sys.stdlib_module_names and not (ROOT / f"{module}.py").is_file()
        }
        self.assertTrue(third_party)
        for module in sorted(third_party):
            with self.subTest(module=module):
                packages = {normalized(package) for package in providers.get(module, [])}
                self.assertTrue(packages & listed, f"{module} comes from {sorted(packages)}, not listed in requirements.in.")

    def test_docker_image_includes_every_module_the_bridge_imports(self):
        copied = docker_copies()
        self.assertLessEqual(program_files("bridge.py") | {"index.html", "VERSION", "LICENSE"}, copied)
        for name in copied - {"requirements.txt"}:
            self.assertTrue((ROOT / name).is_file(), name)

    def test_the_map_library_ships_unmodified_everywhere(self):
        for name, digest in MAP_LIBRARY.items():
            with self.subTest(name=name):
                self.assertEqual(hashlib.sha256((ROOT / name).read_bytes()).hexdigest(), digest)
                self.assertIn(name, build_release.COMMON_FILES)
                self.assertIn(name, docker_copies())
        dockerfile = (ROOT / "Dockerfile").read_text("utf-8")
        self.assertIn(" ".join(MAP_LIBRARY) + " ./vendor/leaflet/\n", dockerfile)


if __name__ == "__main__":
    unittest.main()
