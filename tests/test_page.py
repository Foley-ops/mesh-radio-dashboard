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

    def test_ids_do_not_need_a_secure_page(self):
        # Browsers offer crypto.randomUUID only on https and localhost pages. Docker can serve this page to other
        # computers over plain http, where calling it would stop the page from starting.
        helper = re.search(r"(?ms)^function randomId\(\)\{.*?^\}", PAGE)
        self.assertIsNotNone(helper, "randomId() is missing")
        self.assertIn("typeof crypto.randomUUID==='function'", helper.group())
        self.assertIn("crypto.getRandomValues(new Uint8Array(16))", helper.group())
        self.assertNotIn("randomUUID", PAGE.replace(helper.group(), ""))
        self.assertIn("client=randomId();", PAGE)
        self.assertEqual(PAGE.count("randomId()"), 4)  # The helper and its three uses.

    def test_status_polls_wait_for_the_access_key(self):
        # The page asks every radio's status every 5 s. Without the key the dashboard would log each refusal.
        poll = re.search(r"(?ms)^async function refreshRadioStatuses\(\)\{.*?^\}", PAGE)
        self.assertIsNotNone(poll, "refreshRadioStatuses() is missing")
        self.assertIn("!$('authPanel').hidden)return;", poll.group())

    def test_page_confirms_the_new_writes_it_offers(self):
        # The bridge refuses these writes without confirm, so a page that drops it breaks the feature.
        for action in ("import_meshcore_contact", "send_advert"):
            with self.subTest(action=action):
                call = re.search(r"api\('/api/action',\{action:'" + action + r"'.*?\},id\)", PAGE)
                self.assertIsNotNone(call)
                self.assertIn("confirm:true", call.group())
        # LoRa settings use the same request text, so look inside the device settings function only.
        editor = re.search(r"(?ms)^async function runMeshtasticDeviceSettings\(.*?^\}", PAGE)
        self.assertIsNotNone(editor, "runMeshtasticDeviceSettings() is missing")
        choose = "const action=writing?'set_meshtastic_device_config':'get_meshtastic_device_config';"
        self.assertIn(choose, editor.group())
        self.assertIn("{action,args,confirm:writing,background}", editor.group())


if __name__ == "__main__":
    unittest.main()
