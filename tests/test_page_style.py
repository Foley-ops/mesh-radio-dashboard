# SPDX-License-Identifier: GPL-3.0-only
import re
import unittest

from support import ROOT

PAGE = (ROOT / "index.html").read_text("utf-8")
# The page's style sheet without its comments.
STYLE = re.sub(r"(?s)/\*.*?\*/", "", re.search(r"(?s)<style>(.*?)</style>", PAGE).group(1))
# Each innermost rule as (selectors, declarations). Rules inside @media blocks are listed too.
RULES = [([s.strip() for s in selectors.split(",")], body)
         for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", STYLE)]


def declared(selector, prop):
    """The value of prop in the last rule that names selector on its own, or None."""
    values = [m.group(1) for selectors, body in RULES if selector in selectors
              for m in re.finditer(r"(?:^|;)\s*" + re.escape(prop) + r"\s*:\s*([^;]+)", body)]
    return values[-1].strip() if values else None


class PageStyleTest(unittest.TestCase):
    def test_text_uses_each_systems_own_font(self):
        # Naming only Windows fonts left macOS on Helvetica and Courier and Linux on its fallback fonts.
        font = re.search(r"--font:([^;]+);", STYLE)
        self.assertIsNotNone(font, "--font is missing")
        font = font.group(1)
        for name in ("-apple-system", '"Segoe UI"', "system-ui", "Roboto", "Ubuntu", '"Noto Sans"', "sans-serif"):
            self.assertIn(name, font)
        mono = re.search(r"--mono:([^;]+);", STYLE).group(1)
        for name in ('"Cascadia Mono"', "Consolas", "ui-monospace", "Menlo", '"DejaVu Sans Mono"', "monospace"):
            self.assertIn(name, mono)
        # Everything else goes through those two lists. Only the emoji button names fonts of its own.
        rest = STYLE.replace(font, "").replace(mono, "")
        emoji = declared(".emoji-trigger", "font")
        self.assertIn('"Apple Color Emoji","Noto Color Emoji"', emoji)
        rest = rest.replace(emoji, "")
        for name in ("Segoe", "Cascadia", "Consolas", "system-ui", "sans-serif", "monospace"):
            self.assertEqual(re.findall(r"[^;{}]*" + name + r"[^;{}]*", rest), [])
        self.assertEqual(declared("body", "font"), "16px var(--font)")
        self.assertEqual(declared("pre", "font-family"), "var(--mono)")
        # Chart labels take the page's monospace from the style sheet, not a Windows-only list in the script.
        self.assertEqual(declared(".operations-chart text", "font-family"), "var(--mono)")
        self.assertNotIn("'font-family':", PAGE)
        self.assertIsNotNone(declared("body", "line-height"))

    def test_headings_at_one_level_share_one_size(self):
        titles = ["h2", ".nearby-card h2", ".history-heading h1", "#overview .overview-heading h2",
                  ".workspace-heading h2"]
        panels = [".operations-heading h3", "#operationsTrafficHeading", "#operationsSettings h2", ".reading-card h3",
                  "#readingsValues .reading-card h3", "#radioActionsWorkspace #controls h2",
                  ".workspace-disclosure #controls h2", ".settings-workspace-grid h2"]
        for level in (titles, panels):
            sizes = {selector: declared(selector, "font-size") for selector in level}
            self.assertEqual(len(set(sizes.values())), 1, sizes)
            self.assertNotIn(None, sizes.values())

    def test_background_glow_is_drawn_once(self):
        # A glow sized by the page repeated below short pages and drew a hard line across the window.
        background = declared("body", "background")
        self.assertRegex(background, r"^radial-gradient\(ellipse [\d.]+rem [\d.]+rem at [^)]*\) no-repeat,var\(--bg\)$")
        self.assertEqual(declared("html", "min-height"), "100%")

    def test_disabled_buttons_do_not_light_up(self):
        self.assertIsNone(declared("button:hover", "border-color"))
        self.assertEqual(declared("button:hover:not(:disabled)", "border-color"), "var(--accent)")
        self.assertEqual(declared("button.primary:hover:not(:disabled)", "background"), "#a6f3df")
        # Remove radio and the other destructive buttons turn red, not mint.
        destructive = re.search(r"\n:is\(#removeRadio,button\.error\):is\(:hover:not\(:disabled\),:focus-visible\)\{([^}]*)\}",
                                STYLE)
        self.assertIsNotNone(destructive)
        self.assertIn("color:var(--bad)", destructive.group(1))

    def test_the_radio_name_in_the_radios_table_has_no_hover_box(self):
        # The name button has no border of its own; button:hover:not(:disabled) outranks .operations-radio button.
        self.assertEqual(declared(".operations-radio button", "border-color"), "transparent")
        self.assertEqual(declared(".operations-radio button:hover:not(:disabled)", "border-color"), "transparent")
        self.assertEqual(declared(".operations-radio button:hover:not(:disabled)", "text-decoration"), "underline")

    def test_state_and_selected_colours_are_defined_once(self):
        for tone in ("good", "warning", "bad"):
            self.assertEqual(declared(f"[data-tone={tone}]", "--tone"), f"var(--{tone})")
            value = re.search(rf"--{tone}:(#[0-9a-f]+);", STYLE).group(1)
            self.assertEqual(STYLE.count(value), 1, tone)
        self.assertEqual(declared(".error", "color"), "var(--bad)")
        self.assertEqual(declared("#notice.error", "background"), "var(--bad-bg)")
        for selector in (".tabs button[aria-pressed=true]", "#operatorMode[aria-pressed=true]",
                         "#addRadio[aria-expanded=true]", ".overview-actions button[aria-pressed=true]",
                         ".nearby-views button[aria-pressed=true]"):
            with self.subTest(selector=selector):
                self.assertEqual(declared(selector, "background"), "var(--selected-bg)")
                self.assertEqual(declared(selector, "border-color"), "var(--selected-line)")


if __name__ == "__main__":
    unittest.main()
