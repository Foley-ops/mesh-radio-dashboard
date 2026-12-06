# SPDX-License-Identifier: GPL-3.0-only
import io
import os
import stat
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from zipfile import ZipFile, ZipInfo

import support  # noqa: F401
import dashboard_updates as updates
from dashboard_updates import PACKAGE_NAME, UpdateError

TAG = "v1.4.0"
DIGEST = "ab" * 32


def release_payload(target="linux-x64", **overrides):
    name = updates.asset_name(TAG, target)
    asset = {"name": name, "state": "uploaded", "digest": "sha256:" + DIGEST, "size": 1000,
             "browser_download_url": f"{updates.RELEASES_URL}/download/{TAG}/{name}"}
    asset.update(overrides)
    return {"tag_name": TAG, "draft": False, "prerelease": False, "assets": [asset]}


def package_files(target):
    files = {f"{PACKAGE_NAME}/{name}": b"x" for name in updates.required_files(target)}
    files[f"{PACKAGE_NAME}/VERSION"] = b"1.4.0\n"
    return files


def make_zip(path, files, links=()):
    with ZipFile(path, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
        for name in links:
            info = ZipInfo(name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(info, "target")


def add_raw_member(path, name):
    """Add a member whose name keeps any backslashes, as a ZIP made elsewhere can have."""
    info = ZipInfo()
    info.filename = name  # ZipInfo(name) would turn backslashes into "/" on Windows.
    with ZipFile(path, "a") as archive:
        archive.writestr(info, b"x")


def make_tar(path, files, extra=()):
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
        for info in extra:
            archive.addfile(info)


def link(name, target, kind=tarfile.SYMTYPE):
    info = tarfile.TarInfo(name)
    info.type, info.linkname = kind, target
    return info


class VersionTest(unittest.TestCase):
    def test_versions_compare_numerically(self):
        self.assertGreater(updates.version_number("1.2.10"), updates.version_number("1.2.9"))

    def test_invalid_versions_are_rejected(self):
        for value in ("1.2", "v1.2.3", "01.2.3", "1.2.3-beta", "1.2.3/..", None):
            with self.subTest(value=value), self.assertRaises(UpdateError):
                updates.version_number(value)


class ReleaseTest(unittest.TestCase):
    def test_each_platform_gets_its_own_asset(self):
        for target in updates.RELEASE_TARGETS:
            with self.subTest(target=target):
                release = updates.parse_release(release_payload(target), target)
                self.assertEqual(release.version, "1.4.0")
                self.assertTrue(release.url.endswith(updates.asset_name(TAG, target)))
                self.assertEqual(release.digest, DIGEST)

    def test_another_platforms_asset_is_not_used(self):
        payload = release_payload("windows-x64")
        with self.assertRaises(UpdateError):
            updates.parse_release(payload, "linux-x64")

    def test_unstable_or_unverified_releases_are_refused(self):
        cases = [
            {**release_payload(), "prerelease": True},
            {**release_payload(), "draft": True},
            release_payload(digest=""),
            release_payload(size=updates.MAX_DOWNLOAD + 1),
            release_payload(browser_download_url="https://example.com/file"),
            release_payload(state="starter"),
        ]
        for payload in cases:
            with self.subTest(payload=payload), self.assertRaises(UpdateError):
                updates.parse_release(payload, "linux-x64")

    def test_unknown_platform_has_no_release(self):
        with self.assertRaises(UpdateError):
            updates.parse_release(release_payload(), None)


class UnpackTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.root = Path(self.folder.name)

    def tearDown(self):
        self.folder.cleanup()

    def unpack(self, archive, target):
        self.output = Path(tempfile.mkdtemp(dir=self.root))
        updates.unpack_release(archive, self.output, "1.4.0", target)

    def test_valid_windows_zip_unpacks(self):
        archive = self.root / "update.zip"
        make_zip(archive, package_files("windows-x64"))
        self.unpack(archive, "windows-x64")
        self.assertTrue((self.output / PACKAGE_NAME / "runtime" / "python.exe").is_file())

    def test_unsafe_zip_paths_are_refused(self):
        unsafe = [f"{PACKAGE_NAME}/../evil.txt", "/etc/evil", f"{PACKAGE_NAME}\\..\\evil.txt", "\\evil.txt",
                  f"{PACKAGE_NAME}/C:runtime/evil.py", f"{PACKAGE_NAME}/C:", f"{PACKAGE_NAME}/NUL",
                  "Other Folder/evil.txt"]
        for index, name in enumerate(unsafe):
            with self.subTest(name=name):
                archive = self.root / f"bad{index}.zip"
                make_zip(archive, package_files("windows-x64"))
                add_raw_member(archive, name)
                with self.assertRaises(UpdateError):
                    self.unpack(archive, "windows-x64")

    def test_backslash_zip_names_stay_in_the_package(self):
        archive = self.root / "backslash.zip"
        make_zip(archive, package_files("windows-x64"))
        add_raw_member(archive, f"{PACKAGE_NAME}/folder\\evil.txt")
        if os.sep == "\\":
            # zipfile reads a backslash as "/" on Windows, so this is a file in a folder of the package.
            self.unpack(archive, "windows-x64")
            self.assertTrue((self.output / PACKAGE_NAME / "folder" / "evil.txt").is_file())
        else:
            with self.assertRaises(UpdateError):
                self.unpack(archive, "windows-x64")

    def test_zip_links_and_duplicate_names_are_refused(self):
        archive = self.root / "link.zip"
        make_zip(archive, package_files("windows-x64"), links=[f"{PACKAGE_NAME}/link"])
        with self.assertRaises(UpdateError):
            self.unpack(archive, "windows-x64")
        archive = self.root / "dupe.zip"
        make_zip(archive, {**package_files("windows-x64"), f"{PACKAGE_NAME}/vERSION": b"1.4.0"})
        with self.assertRaises(UpdateError):
            self.unpack(archive, "windows-x64")

    def test_valid_tarball_with_internal_link_unpacks(self):
        archive = self.root / "update.tar.gz"
        files = package_files("linux-x64")
        files.pop(f"{PACKAGE_NAME}/runtime/bin/python3")
        files[f"{PACKAGE_NAME}/runtime/bin/python3.14"] = b"#!"
        make_tar(archive, files, [link(f"{PACKAGE_NAME}/runtime/bin/python3", "python3.14")])
        self.unpack(archive, "linux-x64")
        self.assertTrue((self.output / PACKAGE_NAME / "runtime" / "bin" / "python3").is_file())

    def test_unsafe_tar_members_are_refused(self):
        cases = {
            "traversal": ([], {f"{PACKAGE_NAME}/../evil": b"x"}),
            "escaping link": ([link(f"{PACKAGE_NAME}/runtime/escape", "../../../etc/passwd")], {}),
            "absolute link": ([link(f"{PACKAGE_NAME}/runtime/abs", "/etc/passwd")], {}),
            "hard link": ([link(f"{PACKAGE_NAME}/runtime/hard", f"{PACKAGE_NAME}/VERSION", tarfile.LNKTYPE)], {}),
            "device": ([link(f"{PACKAGE_NAME}/dev", "", tarfile.CHRTYPE)], {}),
        }
        for label, (extra, files) in cases.items():
            with self.subTest(label):
                archive = self.root / f"{label}.tar.gz"
                make_tar(archive, {**package_files("linux-x64"), **files}, extra)
                with self.assertRaises(UpdateError):
                    self.unpack(archive, "linux-x64")

    def test_too_many_files_are_refused(self):
        archive = self.root / "many.tar.gz"
        make_tar(archive, package_files("macos-arm64"))
        with mock.patch.object(updates, "MAX_FILES", 3), self.assertRaises(UpdateError):
            self.unpack(archive, "macos-arm64")

    def test_wrong_version_is_refused(self):
        archive = self.root / "old.tar.gz"
        make_tar(archive, {**package_files("linux-arm64"), f"{PACKAGE_NAME}/VERSION": b"1.3.0\n"})
        with self.assertRaises(UpdateError):
            self.unpack(archive, "linux-arm64")


class UpdateManagerTest(unittest.TestCase):
    def test_unmanaged_install_explains_how_to_update(self):
        manager = updates.UpdateManager(Path(tempfile.mkdtemp()), None, None, None, None)
        with self.assertRaises(UpdateError) as caught:
            manager.start("99.0.0", True)
        self.assertIn(updates.LAUNCHER, str(caught.exception))

    def test_docker_points_to_compose(self):
        manager = updates.UpdateManager(Path(tempfile.mkdtemp()), None, None, None, None)
        with mock.patch.object(updates, "DISTRIBUTION", "docker"):
            hint = manager.status()["install_hint"]
            self.assertIn("docker compose up -d --build", hint)
            self.assertIn(".env", hint)


if __name__ == "__main__":
    unittest.main()
