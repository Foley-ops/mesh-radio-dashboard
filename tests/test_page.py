# SPDX-License-Identifier: GPL-3.0-only
import re
import unittest

from support import ROOT

PAGE = (ROOT / "index.html").read_text("utf-8")


class PageTest(unittest.TestCase):
    def test_every_api_call_sends_the_access_key(self):
        # Only the sign-in request may skip api(), which adds X-Mesh-Token to every request.
        self.assertEqual(re.findall(r"fetch\(([^,)]*)", PAGE), ["'/api/sign-in'", "path"])
        self.assertIn("const headers={'X-Mesh-Token':localStorage.getItem(tokenKey)||''};", PAGE)
        self.assertIn("fetch(path,body?{method:'POST',headers,body:JSON.stringify(body)}:{headers})", PAGE)

    def test_page_keeps_sign_in_and_new_header(self):
        for element in ('id="authPanel"', 'id="consoleHead"', 'id="helpDialog"', 'id="channelManager"',
                        'data-platform="@@PLATFORM@@"'):
            self.assertIn(element, PAGE)
        self.assertNotRegex(PAGE, r"(?m)^(<<<<<<<|=======|>>>>>>>)")

    def test_windows_wording_only_in_windows_help(self):
        for line in PAGE.splitlines():
            if re.search(r"Device Manager|in Windows|MAC address or COM port", line):
                self.assertIn('data-os="windows"', line)
        for system in ("windows", "macos", "linux"):
            self.assertIn(f'<li data-os="{system}">', PAGE)
            self.assertIn(f"html:not([data-platform={system}]) [data-os={system}]", PAGE)


if __name__ == "__main__":
    unittest.main()
