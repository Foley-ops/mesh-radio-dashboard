# SPDX-License-Identifier: GPL-3.0-only
import re
import unittest

from support import ROOT

PAGE = (ROOT / "index.html").read_text("utf-8")
# The page's style sheet without its comments.
STYLE = re.sub(r"(?s)/\*.*?\*/", "", re.search(r"(?s)<style>(.*?)</style>", PAGE).group(1))


def without_media(css):
    """The style sheet without its @media blocks."""
    kept, end = [], 0
    for match in re.finditer(r"@media[^{]*\{", css):
        if match.start() < end:
            continue
        kept.append(css[end:match.start()])
        depth, end = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(css[end], 0)
            end += 1
    return "".join(kept) + css[end:]


TOP = without_media(STYLE)
# Each rule outside @media blocks as (selectors, declarations), in page order.
RULES = [([s.strip() for s in selectors.split(",")], body)
         for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", TOP)]


def declared(selector, prop):
    """The value of prop in the last rule that names selector on its own, or None."""
    values = [m.group(1) for selectors, body in RULES if selector in selectors
              for m in re.finditer(r"(?:^|;)\s*" + re.escape(prop) + r"\s*:\s*([^;]+)", body)]
    return values[-1].strip() if values else None


def contrast(first, second):
    """The WCAG contrast ratio of two #rrggbb colours."""
    def luminance(colour):
        channels = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    light, dark = sorted((luminance(first), luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


def colour(name):
    """The last value the page gives a #rrggbb custom property outside @media blocks."""
    return re.findall(r"(?<![\w-])" + re.escape(name) + r":(#[0-9a-f]{6});", TOP)[-1]


def media(query):
    """The rules inside every @media block with exactly this condition, joined."""
    blocks = []
    for match in re.finditer(r"@media\s*" + re.escape(query) + r"\s*\{", STYLE):
        depth, end = 1, match.end()
        while depth:
            depth += {"{": 1, "}": -1}.get(STYLE[end], 0)
            end += 1
        blocks.append(STYLE[match.end():end - 1])
    return "\n".join(blocks)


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

    def test_warning_and_poor_readings_say_so_in_words(self):
        # A reading's state must not rest on colour alone.
        for tone, word in (("warning", "Warning"), ("bad", "Poor")):
            for reading in ("dd .reading", ".fleet-metric strong"):
                with self.subTest(reading=reading, tone=tone):
                    self.assertEqual(declared(f"{reading}[data-tone={tone}]::after", "content"), f'" · {word}"')

    def test_phone_layout_keeps_the_radio_name_and_shows_more_tabs(self):
        phone = media("(max-width:620px)")
        self.assertIn(".radio-field{flex:1 1 100%}", phone)
        # The picker gets a row of its own, no longer capped at 19rem, and Add radio and Remove radio share the next.
        self.assertIn(".radio-picker-row select{flex:1 1 100%;max-width:none}", phone)
        self.assertIn(".radio-picker-row button{flex:1 1 0}", phone)
        self.assertRegex(phone, r"\.workspace-nav \.tabs\{[^}]*(?<!-webkit-)mask-image:linear-gradient\(90deg,#000 calc\(100% - 32px\),transparent\)")
        self.assertIn('.workspace-nav .tabs::after{content:"";flex:0 0 24px}', phone)
        self.assertIn(".telemetry-tile header{flex-direction:column", media("(max-width:460px)"))

    def test_a_focused_phone_tab_is_scrolled_clear_of_the_fade(self):
        # Browsers leave a partly shown tab under the 32px fade when it gets keyboard focus.
        self.assertRegex(media("(max-width:620px)"), r"\.workspace-nav \.tabs\{[^}]*scroll-padding-inline:32px")
        self.assertIn("\n$('tabs').addEventListener('focusin',event=>event.target.scrollIntoView({block:'nearest',"
                      "inline:'nearest'}));", PAGE)

    def test_add_radio_form_fills_its_row(self):
        self.assertEqual(declared(".radio-form-panel .row>label", "flex"), "1 1 8rem")
        self.assertEqual(declared(".radio-form-panel .row>label:has(#radioAddress)", "flex"), "2 1 15rem")
        # Every field and button in the form is one height.
        self.assertRegex(STYLE, r"\n\.radio-form-panel :is\(input,select,button\)\{min-height:\d+px\}")
        self.assertIn("\n.radio-form-panel :is(input,select){width:100%;min-width:0}", STYLE)
        self.assertIn(".radio-form-panel .row>label:has(#radioLabel){flex-basis:100%}", media("(max-width:620px)"))

    def test_command_form_checkboxes_sit_beside_their_text(self):
        self.assertIn("\n:is(#fields,#advancedCommandFields) label:has(>input[type=checkbox]){display:flex;"
                      "flex-direction:row-reverse;justify-content:flex-end;align-items:center", STYLE)

    def test_channel_tables_line_up(self):
        self.assertEqual(declared(".channel-manager thead th:last-child", "text-align"), "right")
        self.assertEqual(declared(".channel-manager tbody td[colspan]", "text-align"), "left")
        # The empty-table note comes after the right-aligned action cells, so it wins.
        cells = [i for i, (selectors, body) in enumerate(RULES) if ".channel-manager tbody td:last-child" in selectors]
        notes = [i for i, (selectors, body) in enumerate(RULES) if ".channel-manager tbody td[colspan]" in selectors]
        self.assertLess(max(cells), min(notes))

    def test_small_buttons_share_one_size(self):
        shared = re.search(r"\n:is\(([^{]*)\)\{padding:5px 8px;font-size:\.82rem;line-height:1\.25\}", STYLE)
        self.assertIsNotNone(shared)
        listed = [selector.strip() for selector in shared.group(1).split(",")]
        for selector in (".channel-thread>button.error", ".slot-list button", ".public-channel-result button",
                         ".message-search-more", ".message-disclosure .row button", ".chat-tools button"):
            self.assertIn(selector, listed)
            # The shared size comes after each button's own rule, so it wins.
            own = [m.start() for m in re.finditer(r"(?:^|[\n},])" + re.escape(selector) + r"[,{]", STYLE)
                   if not shared.start() <= m.start() < shared.end()]
            self.assertTrue(own and max(own) < shared.start(), selector)

    def test_fields_and_selected_borders_are_easy_to_see(self):
        self.assertEqual(declared(".compose textarea", "border-color"), "var(--field-line)")
        self.assertIn("\ninput,select,textarea,.compose textarea{border-color:var(--field-line)}", STYLE)
        cards = [colour(name) for name in ("--surface", "--surface-inset")] + ["#101e2b", "#0c1825"]
        for line in ("--field-line", "--selected-line"):
            for card in cards:
                self.assertGreaterEqual(contrast(colour(line), card), 3, (line, card))
        placeholder = re.search(r"\n::placeholder\{color:(#[0-9a-f]{6});opacity:1\}", STYLE)
        self.assertIsNotNone(placeholder)
        for field in cards:
            self.assertGreaterEqual(contrast(placeholder.group(1), field), 4.5)
        more = media("(prefers-contrast:more)")
        for name in ("--line", "--muted", "--field-line"):
            self.assertIn(name + ":#", more)
        self.assertIn("--selected-line:var(--accent)", more)

    def test_focus_rings_stay_visible(self):
        # Rings outside buttons in scrolling lists were cut off, so they are drawn inside.
        inside = re.search(r"\n:is\(([^)]*)\) button:focus-visible\{outline-offset:-\d+px\}", STYLE)
        self.assertIsNotNone(inside)
        for scroller in (".threads", ".message-search-results", ".public-channel-list", ".slot-list", ".workspace-nav .tabs"):
            self.assertIn(scroller, inside.group(1).split(","))
        self.assertEqual(declared("a:focus-visible", "outline"), "2px solid var(--accent)")
        # Map tiles cover the map's own outline, so the ring is drawn again above them.
        for name in ("#nodeMap", "#trackingMap"):
            self.assertEqual(declared(name + ":focus-visible", "outline"), "2px solid var(--accent)")
            self.assertEqual(declared(name + ":focus-visible::after", "z-index"), "1001")
            self.assertEqual(declared(name + ":focus-visible::after", "outline"), "inherit")

    def test_touch_screens_get_tall_controls(self):
        touch = media("(pointer:coarse)")
        rule = re.search(r"\n  main :is\(button,select,input:not\(\[type=checkbox\],\[type=radio\]\)\),\n([^{]*)\{min-height:(\d+)px\}", touch)
        self.assertIsNotNone(rule)
        self.assertGreaterEqual(int(rule.group(2)), 40)
        # The compact console buttons set their own small height, so these use the same selectors to win.
        for compact in ("#messenger .traffic-toolbar button", "#messenger .message-reply",
                        ".operator-panel button:not(.primary,.emoji-trigger,.emoji-option)"):
            self.assertIn(compact, rule.group(1))
            self.assertRegex(TOP, r"(?:^|[\n},])" + re.escape(compact) + r"[,{][^}]*min-height:2\dpx")

    def test_windows_contrast_themes_keep_selection_and_status_visible(self):
        forced = media("(forced-colors:active)")
        selected = re.search(r":is\(button\[aria-pressed=true\],button\[aria-current=true\],#addRadio\[aria-expanded=true\],"
                             r"\.emoji-trigger\[aria-expanded=true\]\)\{\s*([^}]*)\}", forced)
        self.assertIsNotNone(selected)
        for declaration in ("forced-color-adjust:none", "background:Highlight!important", "color:HighlightText!important"):
            self.assertIn(declaration, selected.group(1))
        self.assertIn("outline-color:CanvasText", forced)
        # A ring inside a selected tab, thread or slot sits on Highlight. The CanvasText rule names an id, so it outranks
        # this one unless this one is important, and a ring on the edge of the Highlight is hard to see.
        self.assertIn(":is(.threads,.message-search-results,.public-channel-list,.slot-list,.workspace-nav .tabs) "
                      "button[aria-pressed=true]:focus-visible,\n  .channel-slot-map button[aria-current=true]:focus-visible"
                      "{outline-color:HighlightText!important;outline-offset:-4px}", forced)
        self.assertIn(".channel-manager tbody tr[data-selected]{outline:2px solid Highlight", forced)
        self.assertIn("#nodeMap:focus-visible::before", forced)
        for marker in (".status::before", ".telemetry-meter span", ".operator-traffic-bar-rx", ".operator-traffic-bar-tx"):
            self.assertIn(marker, forced)

    def test_maps_skip_animations_when_asked_for_less_motion(self):
        options = re.search(r"(?ms)^function mapOptions\(\)\{.*?^\}", PAGE)
        self.assertIsNotNone(options)
        self.assertIn("const calm=matchMedia('(prefers-reduced-motion: reduce)').matches;", options.group())
        for option in ("zoomAnimation", "fadeAnimation", "markerZoomAnimation", "inertia"):
            self.assertIn(option + ":!calm", options.group())
        self.assertEqual(re.findall(r"L\.map\(([^)]*\))", PAGE), ["'nodeMap',mapOptions()", "'trackingMap',mapOptions()"])

    def test_every_dialog_uses_the_theme(self):
        # A dialog that no rule names keeps the browser's own white border.
        for tag, name in re.findall(r"(<dialog id=\"(\w+)\"[^>]*>)", PAGE):
            with self.subTest(dialog=name):
                selectors = ["#" + name] + ["." + item for item in re.findall(r"[\w-]+", " ".join(
                    re.findall(r'class="([^"]*)"', tag)))]
                self.assertIn("0 20px 50px #000a", [declared(selector, "box-shadow") for selector in selectors])

    def test_help_keeps_the_user_guide_link_above_its_contents(self):
        # The link has a row of its own. With only two rows, the first heading covered it and took its clicks.
        rows = declared("#helpDialog[open]", "grid-template-rows")
        self.assertEqual(rows, "auto auto minmax(0,1fr)")
        dialog = re.search(r'(?s)<dialog id="helpDialog".*?</dialog>', PAGE).group()
        self.assertLess(dialog.index('href="/user-guide"'), dialog.index('class="help-content"'))


if __name__ == "__main__":
    unittest.main()
