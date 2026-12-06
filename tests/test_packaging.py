# SPDX-License-Identifier: GPL-3.0-only
"""The downloads and the Docker image must carry every program file the dashboard imports."""

import ast
import re
import unittest

import support
import build_release

ROOT = support.ROOT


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


def docker_copies():
    dockerfile = (ROOT / "Dockerfile").read_text("utf-8").replace("\\\n", " ")
    copied = set()
    for line in re.findall(r"^COPY\s+(.+)$", dockerfile, re.MULTILINE):
        copied.update(line.split()[:-1])
    return copied


class PackagingTest(unittest.TestCase):
    def test_downloads_include_every_program_file(self):
        needed = program_files("bridge.py") | program_files("dashboard_launcher.py") | program_files("build_release.py")
        self.assertLessEqual({"channel_library.py", "meshcore_ble.py", "meshcore_contacts.py"}, needed)
        self.assertLessEqual(needed | {"index.html", "VERSION", "LICENSE"}, set(build_release.COMMON_FILES))

    def test_listed_files_exist(self):
        for name in build_release.COMMON_FILES + sum(build_release.LAUNCHERS.values(), ()):
            self.assertTrue((ROOT / name).is_file(), name)
        self.assertFalse((ROOT / "build_windows_zip.py").exists(), "build_release.py replaced build_windows_zip.py.")

    def test_docker_image_includes_every_module_the_bridge_imports(self):
        copied = docker_copies()
        self.assertLessEqual(program_files("bridge.py") | {"index.html", "VERSION", "LICENSE"}, copied)
        for name in copied - {"requirements.txt"}:
            self.assertTrue((ROOT / name).is_file(), name)


if __name__ == "__main__":
    unittest.main()
