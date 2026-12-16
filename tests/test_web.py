"""Tests for the web app: asset resolution and the routes that serve it."""

from __future__ import annotations

import colorsys
import http.client
import itertools
import json
import re
from pathlib import Path
import struct

from ilan import web
from ilan.models import (
    AGENT_IN_LOOP_LABEL,
    CANCEL_MESSAGE,
    MAX_NOTES_LENGTH,
    REASONING_LEVELS,
    TAP_MESSAGE,
    TaskStatus,
)
from ilan.server import ROUTES, IlanServer


def _raw(server: IlanServer, path: str) -> http.client.HTTPResponse:
    """GET *path* verbatim, without following redirects or normalising the path.

    ``urlopen`` would collapse ``..`` segments client-side and silently follow
    the 302, which are exactly the two behaviours these tests need to observe.
    """
    port = server._test_port  # type: ignore[attr-defined]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path)
    return conn.getresponse()


# ── read_asset ──────────────────────────────────────────────────────────

def test_read_asset_returns_bytes_for_a_real_asset():
    assert web.read_asset("index.html").startswith(b"<!DOCTYPE html>")


def test_read_asset_rejects_parent_traversal():
    assert web.read_asset("../server.py") is None
    assert web.read_asset("../../ilan/server.py") is None


def test_read_asset_rejects_absolute_path():
    assert web.read_asset("/etc/hosts") is None


def test_read_asset_returns_none_for_missing_file():
    assert web.read_asset("nope.js") is None


def test_read_asset_returns_none_for_a_directory():
    assert web.read_asset(".") is None


def test_content_type_known_and_unknown():
    assert web.content_type("app.css") == "text/css; charset=utf-8"
    assert web.content_type("icon-180.png") == "image/png"
    assert web.content_type("m.webmanifest") == "application/manifest+json"
    assert web.content_type("notes.txt") == web.DEFAULT_CONTENT_TYPE


# ── routes ──────────────────────────────────────────────────────────────

def test_root_redirects_to_app(ilan_server: IlanServer):
    resp = _raw(ilan_server, "/")
    assert resp.status == 302
    assert resp.getheader("Location") == "/app/"


def test_app_index_serves_html(ilan_server: IlanServer):
    resp = _raw(ilan_server, "/app/")
    body = resp.read()
    assert resp.status == 200
    assert resp.getheader("Content-Type") == "text/html; charset=utf-8"
    assert b"<title>ilan</title>" in body


def test_app_bare_path_also_serves_index(ilan_server: IlanServer):
    assert _raw(ilan_server, "/app").status == 200


def test_app_serves_script_and_style(ilan_server: IlanServer):
    js = _raw(ilan_server, "/app/app.js")
    assert js.status == 200
    assert js.getheader("Content-Type") == "text/javascript; charset=utf-8"
    assert b"ilan web app" in js.read()

    css = _raw(ilan_server, "/app/app.css")
    assert css.status == 200
    assert css.getheader("Content-Type") == "text/css; charset=utf-8"


def test_app_serves_the_markdown_renderer(ilan_server: IlanServer):
    # app.js takes its escape helper from markdown.js at load time, so a
    # missing renderer breaks the whole page rather than just its formatting.
    js = _raw(ilan_server, "/app/markdown.js")
    assert js.status == 200
    assert js.getheader("Content-Type") == "text/javascript; charset=utf-8"
    assert b"MD" in js.read()


def test_index_loads_markdown_before_app(ilan_server: IlanServer):
    """Order matters: app.js reads MD.escapeHtml while it is being evaluated."""
    body = _raw(ilan_server, "/app/").read().decode()
    assert body.index("markdown.js") < body.index("app.js")


def test_app_serves_manifest_and_png_icon(ilan_server: IlanServer):
    manifest = _raw(ilan_server, "/app/manifest.webmanifest")
    assert manifest.status == 200
    assert manifest.getheader("Content-Type") == "application/manifest+json"
    assert json.loads(manifest.read())["short_name"] == "ilan"

    for name, side in (("icon-180.png", 180), ("icon-512.png", 512)):
        icon = _raw(ilan_server, f"/app/{name}")
        assert icon.status == 200, name
        # An apple-touch-icon served as application/octet-stream is the kind of
        # thing iOS declines silently, so pin the type as well as the status.
        assert icon.getheader("Content-Type") == "image/png", name
        data = icon.read()
        # iOS drops a home-screen icon that is not a real PNG, so assert the
        # magic bytes rather than just a 200 — and read the dimensions out of
        # the IHDR chunk, since a wrongly sized icon still passes every other
        # check here.
        assert data.startswith(b"\x89PNG\r\n\x1a\n"), name
        width, height = struct.unpack(">II", data[16:24])
        assert (width, height) == (side, side), f"{name} is {width}x{height}"


def test_every_manifest_icon_exists_and_matches_its_declared_size():
    """The manifest is hand-maintained, so it can drift from what ships.

    A missing or mis-declared icon is invisible until a phone quietly falls
    back to a screenshot of the page, which is not something a status code
    would ever reveal.
    """
    manifest = json.loads(web.read_asset("manifest.webmanifest"))
    assert manifest["icons"], "manifest declares no icons"

    for entry in manifest["icons"]:
        data = web.read_asset(entry["src"])
        assert data is not None, f"{entry['src']} is declared but not shipped"
        assert data.startswith(b"\x89PNG\r\n\x1a\n"), entry["src"]
        assert entry["type"] == "image/png", entry["src"]
        width, height = struct.unpack(">II", data[16:24])
        assert f"{width}x{height}" == entry["sizes"], (
            f"{entry['src']} is {width}x{height} but declares {entry['sizes']}"
        )


def test_apple_touch_icon_is_declared_and_shipped():
    """iOS reads the home-screen icon from this link tag, not the manifest."""
    index = web.read_asset("index.html").decode()
    assert 'rel="apple-touch-icon" href="icon-180.png"' in index
    assert web.read_asset("icon-180.png") is not None


def test_engine_colour_classes_are_defined_in_both_schemes():
    """The colour cue spans two files, so it can half-break silently.

    app.js picks a class name and app.css colours it; rename one and the task
    name simply renders in the default colour, which no status code or smoke
    test would ever notice. Both schemes must define both variables too — a
    variable declared only in the light block leaves dark mode uncoloured.
    """
    js = web.read_asset("app.js").decode()
    css = web.read_asset("app.css").decode()

    classes = set(re.findall(r"'(engine-[a-z]+)'", js))
    assert classes == {"engine-claude", "engine-codex", "engine-gemini"}, classes

    for name in classes:
        assert f".{name} {{" in css, f"{name} is used by app.js but not styled"

    # Once in :root (light) and once in the prefers-color-scheme: dark block.
    for var in ("--engine-claude", "--engine-codex", "--engine-gemini"):
        assert css.count(f"{var}:") == 2, f"{var} is not defined for both schemes"

    # Codex must always be lighter than Gemini regardless of colour scheme.
    light, dark = _scheme_values(css)
    for scheme, values in (("light", light), ("dark", dark)):
        codex_lum = _contrast(values["--engine-codex"], "#000000")
        gemini_lum = _contrast(values["--engine-gemini"], "#000000")
        assert codex_lum > gemini_lum, (
            f"{scheme}: --engine-codex ({values['--engine-codex']}) should be "
            f"lighter than --engine-gemini ({values['--engine-gemini']})"
        )


def test_every_task_status_has_a_border_colour():
    """A status with no ``.rs-*`` rule silently falls back to a neutral border.

    Nothing else would notice: the card still renders, just without the cue.
    Deriving the expected set from ``TaskStatus`` rather than listing it here
    means adding a status to the enum without giving the web app a colour for
    it fails this test.
    """
    css = web.read_asset("app.css").decode()

    # The statuses the list can actually display: the stored ones, plus the
    # AGENT_IN_LOOP label that display_status() substitutes for two of them.
    displayed = {s.value for s in TaskStatus} | {AGENT_IN_LOOP_LABEL}

    mapping = dict(re.findall(
        r"\.rs-([A-Z_]+)\s*\{\s*--row-status:\s*var\((--st-[a-z-]+)\)", css,
    ))
    assert set(mapping) == displayed, (
        f"missing: {displayed - set(mapping)}; extra: {set(mapping) - displayed}"
    )

    # Each border colour must exist in both schemes, or one mode loses the cue.
    for status, var in mapping.items():
        assert css.count(f"{var}:") == 2, (
            f"{status} uses {var}, which is not defined for both colour schemes"
        )


def _scheme_values(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """The custom properties as light mode sets them, and as dark mode does.

    Dark mode only overrides some of them, so its map starts from light's and
    is updated — which is what the cascade does.
    """
    root = re.search(r":root \{(.*?)\n\}", css, re.S)
    dark = re.search(r"@media \(prefers-color-scheme: dark\) \{(.*?)\n  \}", css, re.S)
    assert root and dark, "the colour schemes are no longer both declared"

    read = lambda block: dict(re.findall(r"(--[a-z-]+):\s*(#[0-9a-f]{3,8});", block))  # noqa: E731
    light = read(root.group(1))
    return light, {**light, **read(dark.group(1))}


def _status_fills(css: str) -> dict[str, str]:
    """Status name → the ``--st-*`` variable its cue is painted with."""
    return dict(re.findall(
        r"\.rs-([A-Z_]+)\s*\{\s*--row-status:\s*var\((--st-[a-z-]+)\)", css,
    ))


def test_sleeping_is_darker_blue_than_working_in_both_schemes():
    """SLEEPING is related to WORKING, but visually quieter than it."""
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    fills = _status_fills(css)

    for scheme, values in (("light", light), ("dark", dark)):
        sleeping = values[fills["SLEEPING"]]
        working = values[fills["WORKING"]]
        assert _relative_luminance(sleeping) < _relative_luminance(working), (
            f"{scheme}: SLEEPING {sleeping} is not darker than WORKING {working}"
        )


def test_the_status_rail_reads_as_a_shape_in_both_schemes():
    """The leading edge is a block of colour, so it needs 3:1 against the card.

    It is not text, so 3:1 is the bar rather than 4.5:1 — but every status has
    to clear it, including the muted pair the old thin border served worst.
    Computed from the palette, so a new status or a retuned colour is checked
    rather than assumed.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for scheme, values in (("light", light), ("dark", dark)):
        card = values["--bg-elevated"]
        for status, var in _status_fills(css).items():
            fill = values[var]
            assert _contrast(fill, card) >= 3.0, (
                f"{scheme}: the {status} rail is {fill} at "
                f"{_contrast(fill, card):.2f}:1 on {card}"
            )


def test_every_status_pill_can_be_read_in_both_schemes():
    """The pill is a filled shape carrying a label, so the label needs 4.5:1.

    The ink defaults to the card's own colour, which is right almost
    everywhere: light mode's card is white and its status fills are dark, dark
    mode's is near-black and its fills are light. The exceptions are declared
    as ``--row-ink`` overrides, and this resolves whichever applies rather than
    trusting that the defaults happen to work — the status palette was tuned
    for *text on a card*, which is exactly the luminance range where neither a
    white nor a black label is safe.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    overridden = {}
    for selectors, ink in re.findall(
        r"^((?:\.rs-[A-Z_]+,?\s*)+)\{\s*--row-ink:\s*(#[0-9a-f]{6});", css, re.M,
    ):
        for status in re.findall(r"\.rs-([A-Z_]+)", selectors):
            overridden[status] = ink

    for scheme, values in (("light", light), ("dark", dark)):
        for status, var in _status_fills(css).items():
            fill = values[var]
            ink = overridden.get(status, values["--bg-elevated"])
            assert _contrast(fill, ink) >= 4.5, (
                f"{scheme}: the {status} pill is {ink} on {fill}, "
                f"only {_contrast(fill, ink):.2f}:1"
            )


def test_the_status_pill_is_one_rule_serving_both_surfaces():
    """The list and the conversation show the status as the same pill.

    They used to differ — a pill on a card, plain coloured text in the header —
    which meant the same fact had two shapes and the eye had to find it twice.
    Sameness here is structural rather than copied: the header reuses the
    card's own ``.row-meta`` container, so a single rule styles both and there
    is no second selector to keep in step.

    The rule still has to out-specify the ``.st-*`` colour it replaces, which a
    single class would not, so a bare ``.status`` must stay unfilled.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()

    rule = re.search(r"\.row-meta \.status \{(.*?)\}", css, re.S)
    assert rule, "the status pill rule is gone"
    assert "background: var(--row-status" in rule.group(1)
    assert "border-radius: 999px" in rule.group(1)

    bare = re.search(r"^\.status \{(.*?)\}", css, re.S | re.M)
    assert bare, ".status is not styled at all"
    assert "background:" not in bare.group(1), (
        "a bare .status fill would beat --row-status on source order in one of "
        "the two places, and only in one of them"
    )

    # Built in one place, so the two surfaces cannot drift into near-identical.
    assert js.count('<span class="status') == 1, (
        "the status span is constructed in more than one place"
    )
    calls = js.count("statusPill(task)") - js.count("function statusPill(task)")
    assert calls == 2, (
        f"the shared status pill has {calls} callers, not the list and the "
        "conversation"
    )


def test_both_surfaces_carry_what_the_pill_needs_to_be_coloured():
    """--row-status comes from an rs-* class, and the pill is silent without it.

    Missing it renders a pill in the plain border grey rather than throwing, so
    every container holding a pill has to set it. Both are checked here because
    the failure looks like a styling choice rather than a bug.
    """
    js = web.read_asset("app.js").decode()

    holders = re.findall(r'class="([^"]*\brow-meta\b[^"]*)"', js)
    assert len(holders) == 2, f"expected two .row-meta containers, found {holders}"

    # The card sets rs-* on the card itself rather than on its meta row, so the
    # class is looked for on the element or on a container in the same template.
    assert re.search(r'<div class="card rs-\$\{esc\(status\)\}', js), (
        "the card no longer sets the status class the pill reads"
    )
    assert re.search(r'class="hdr-sub row-meta rs-\$\{esc\(status\)\}', js), (
        "the conversation header no longer sets the status class the pill reads"
    )


def test_the_conversation_header_does_not_name_the_backend():
    """Asked for, and the information is not lost with the word.

    The task name in the title above is already coloured by backend, the same
    as in the list, so the line was spending width to repeat in a word what the
    colour was saying. The ••• sheet still names it, on the entry that changes
    it — which is why this checks the sub-line rather than the file.
    """
    js = web.read_asset("app.js").decode()

    sub = re.search(r"const sub = \[(.*?)\]", js, re.S)
    assert sub, "the conversation sub-line is gone"
    assert "task.engine" not in sub.group(1), (
        f"the backend is still on the sub-line: {sub.group(1).strip()}"
    )
    assert "task.model" not in sub.group(1), (
        "the model id is back on the sub-line; the max tag beside the status already names it"
    )
    assert "sleepSuffix(" not in sub.group(1), (
        "sleep progress belongs beside the SLEEPING status, not on the sub-line"
    )
    assert "replyEverySuffix(" in sub.group(1), (
        "the line should keep the task's active reply cycle"
    )

    # The compensating signal, and the reason removing the word is not a loss.
    assert "engineClass(task)" in js, (
        "nothing colours the task name by backend any more"
    )


def test_the_card_border_is_thick_enough_to_read_its_colour():
    """A hairline border carries the hue but not legibly.

    At 1px the status colour was present and still hard to tell apart at arm's
    length, worst on the muted DONE and DISCARDED tones. Nothing else would
    catch a revert to 1px: the colour would still be correct, just unreadable.
    """
    css = web.read_asset("app.css").decode()
    match = re.search(
        r"\.card \{[^}]*?border:\s*(\d+)px solid var\(--row-status", css, re.S,
    )
    assert match, "the card no longer takes its border colour from --row-status"
    assert int(match.group(1)) >= 2, (
        f"card border is {match.group(1)}px; 1px is not legible enough to "
        "distinguish the status colours"
    )

    # The leading edge is widened into a rail. An outline of any thickness is
    # four thin lines the eye reads as the shape of the card; one wide edge is
    # a block of colour that lines up down the list.
    rail = re.search(r"\.card \{[^}]*?border-left-width:\s*(\d+)px", css, re.S)
    assert rail, "the card's leading edge is no longer widened into a rail"
    assert int(rail.group(1)) >= int(match.group(1)) * 4, (
        f"the rail is {rail.group(1)}px against a {match.group(1)}px outline, "
        "which is not enough to read as a different thing"
    )


def _relative_luminance(colour: str) -> float:
    """WCAG relative luminance of a ``#rrggbb`` string."""
    channels = (int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _relative_luminance(a), _relative_luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def test_each_quiet_action_takes_its_ink_from_its_own_variable():
    """Tap and Done colour themselves, not from a status.

    Reusing a status colour would tie a control to one, so a later tweak to how
    AGENT_FINISHED reads on a card would silently restyle a button in the same
    edit. --act-done is deliberately not --st-done, which is the DONE *status*
    and an unrelated colour.
    """
    css = web.read_asset("app.css").decode()
    for selector, var in (
        (".act-tap", "--act-tap"), (".act-done", "--act-done"), (".act-notes", "--act-notes"),
    ):
        rule = re.search(rf"\{selector} \{{(.*?)\}}", css, re.S)
        assert rule, f"no rule for {selector}"
        assert f"color: var({var})" in rule.group(1), (
            f"{selector} no longer takes its ink from {var}"
        )


def test_every_quiet_action_is_legible_on_the_card():
    """These colours are ink now, which is a stricter test than being a fill.

    As fills they only had to carry their own label. As text on the card they
    need 4.5:1 against the card itself, in both schemes — and the amber that
    served as a fill does not: #a56800 was chosen to sit *under* white text and
    manages 3.71:1 as text on a dark card.

    Resolved per scheme rather than counted, so a colour that works in both can
    be declared once and inherited by the dark block.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for var in ("--act-tap", "--act-done", "--act-notes"):
        for scheme, values in (("light", light), ("dark", dark)):
            ink, card = values[var], values["--bg-elevated"]
            assert _contrast(ink, card) >= 4.5, (
                f"{scheme}: {var} is {ink} on {card}, "
                f"only {_contrast(ink, card):.2f}:1"
            )


def test_exactly_one_card_action_is_filled():
    """The hierarchy is the point of the design, so it is asserted directly.

    Three filled buttons is what this replaced: with everything shouting, the
    card's own status colour — the only one of them carrying information — lost
    to its own buttons. Colour is spent once, on the way into the task.

    Counted rather than named, so filling a second one fails here even if the
    one that is meant to lead still leads.
    """
    css = web.read_asset("app.css").decode()

    filled = []
    for selector in (".act-tap", ".act-done", ".act-revive", ".act-notes", ".act-details"):
        rule = re.search(rf"\{selector} \{{(.*?)\}}", css, re.S)
        assert rule, f"no rule for {selector}"
        background = re.search(r"background:\s*([^;]+);", rule.group(1))
        if background and background.group(1).strip() not in ("none", "transparent"):
            filled.append(selector)

    assert filled == [".act-details"], (
        f"expected only the way into the task to be filled, found {filled}"
    )


def test_the_leading_action_reads_as_a_control():
    """The filled one is identified by its fill, so the fill has to carry it.

    Two separate bars: 3:1 against the card for the fill to register as a
    control at all, and 4.5:1 for the label sitting on it.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    rule = re.search(r"\.act-details \{(.*?)\}", css, re.S)
    assert rule, "the leading action has no rule"
    assert "background: var(--accent)" in rule.group(1)

    for scheme, values in (("light", light), ("dark", dark)):
        fill, card, label = (
            values["--accent"], values["--bg-elevated"], values["--accent-contrast"],
        )
        assert _contrast(fill, card) >= 3.0, (
            f"{scheme}: the fill is {_contrast(fill, card):.2f}:1 on the card"
        )
        assert _contrast(fill, label) >= 4.5, (
            f"{scheme}: its label is {_contrast(fill, label):.2f}:1 on it"
        )


def test_the_quiet_actions_are_bounded_as_visibly_as_anything_else_in_the_app():
    """Their hairline is tinted and low-contrast, which is deliberate.

    It is not what identifies them — the text label and the glyph do that, both
    at 4.5:1 — so this is not held to the 3:1 that an edge carrying meaning on
    its own would need. What it is held to is the app's own standard: the same
    hairline every field, card and button already draws. Measured against
    --border rather than against an absolute, so the comparison is with a bar
    the app has already accepted everywhere else.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for selector, var in (
        (".act-tap", "--act-tap"), (".act-done", "--act-done"), (".act-notes", "--act-notes"),
    ):
        rule = re.search(rf"\{selector} \{{(.*?)\}}", css, re.S)
        assert rule, f"no rule for {selector}"
        mix = re.search(
            rf"border-color:\s*color-mix\(in srgb, var\({var}\) (\d+)%, transparent\)",
            rule.group(1),
        )
        assert mix, f"{selector} no longer draws a hairline tinted with {var}"

        pct = int(mix.group(1)) / 100
        for scheme, values in (("light", light), ("dark", dark)):
            card = values["--bg-elevated"]
            edge = _mix(values[var], card, pct)
            plain = _contrast(values["--border"], card)
            assert _contrast(edge, card) >= plain, (
                f"{scheme}: {selector}'s edge is {_contrast(edge, card):.2f}:1 on "
                f"the card, fainter than the app's own border at {plain:.2f}:1"
            )


def test_every_card_action_is_a_full_size_tap_target():
    """These were 36px, under the 44px minimum the rest of the app keeps.

    Small buttons in a row are the ones a thumb misses, and this row is the
    only place in the app that had any.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\n\.act \{(.*?)\}", css, re.S)
    assert rule, "the card actions have no sizing rule"
    assert "min-height: var(--tap)" in rule.group(1), (
        "the card actions no longer claim the shared 44px minimum"
    )


def test_every_glyph_resolves_to_a_symbol_in_the_sprite():
    """A <use> pointing at nothing renders nothing, and throws nothing.

    The button would still be there, still be tappable, and simply have lost
    its icon — so nothing else in the suite would notice. Both directions are
    checked: every reference resolves, and no symbol is left unused — and no
    id is defined twice, which the set comparison alone would hide.
    """
    js = web.read_asset("app.js").decode()
    html = web.read_asset("index.html").decode()

    ids = re.findall(r'<symbol id="([^"]+)"', html)
    defined = set(ids)
    assert defined, "the icon sprite defines no symbols"
    assert len(ids) == len(defined), (
        f"defined twice: {sorted(i for i in defined if ids.count(i) > 1)}"
    )

    keys = re.search(r"const ICONS = \{(.*?)\};", js, re.S)
    assert keys, "app.js no longer names its glyphs"
    referenced = set(re.findall(r"'([^']+)'", keys.group(1)))
    assert referenced, "the glyph table is empty"

    assert referenced <= defined, (
        f"these glyphs are used but not defined: {sorted(referenced - defined)}"
    )
    assert defined <= referenced, (
        f"these symbols are defined but never used: {sorted(defined - referenced)}"
    )

    assert '<use href="#${ICONS[name]}">' in js, (
        "the glyphs are no longer pulled from the sprite by id"
    )


def test_the_card_buttons_run_tap_done_details():
    """The ones that act on the task sit together; the one that leaves is last.

    A closed card shows its way back in the same position, so in source order
    the revive button comes first — it and Tap/Done are the two arms of one
    condition — and Details, outside the condition, is last for every card.
    Note sits between them: offered on every card like Details, so outside the
    condition too, and before Details so the filled button stays last.
    """
    js = web.read_asset("app.js").decode()
    row = re.search(r'<div class="row-actions">(.*?)</div>', js, re.S)
    assert row, "the card no longer has an actions row"
    order = re.findall(r"data-(revive|tap|done|notes|details)=", row.group(1))
    assert order == ["revive", "tap", "done", "notes", "details"], order


def test_a_closed_card_offers_its_way_back_where_tap_and_done_would_be():
    """Neither Tap nor Done means anything once a task is closed, but reopening
    it does — and it used to take opening the conversation to reach.

    There is no agent left to tap and closing something already DONE is not an
    action worth offering, so the closed card swaps that pair for the one
    button that applies. One condition decides both sides: two conditions is
    how they drift apart, which is exactly what happened once before when Done
    was gated and Tap was not. Details sits outside the condition, so every
    card keeps its way in.
    """
    js = web.read_asset("app.js").decode()
    row = re.search(r'<div class="row-actions">(.*?)</div>', js, re.S)
    assert row, "the card no longer has an actions row"

    gated = re.search(
        r"\$\{TERMINAL_STATUSES\.has\(task\.status\) \? `(.*?)` : `(.*?)`\}",
        row.group(1), re.S,
    )
    assert gated, "the card's actions are no longer one condition on the task being closed"
    closed, open_ = gated.group(1), gated.group(2)

    assert "data-revive=" in closed, "a closed card is not offered a way back"
    assert "data-tap=" not in closed and "data-done=" not in closed, (
        "Tap or Done is offered on a closed task"
    )
    assert "reviveAction(task).short" in closed, (
        "the card's label no longer comes from the one table the endpoint does"
    )

    assert "data-tap=" in open_ and "data-done=" in open_, "an open card lost Tap or Done"
    assert "data-revive=" not in open_, "an open card is offered a way back it does not need"

    outside = row.group(1).replace(gated.group(0), "")
    assert "data-details=" in outside, (
        "Details is inside the condition, leaving one kind of card without it"
    )


def test_the_amber_stays_off_the_backend_colour_it_sits_beside():
    """Tap's amber and the Claude task-name amber appear in the same card.

    The dark-mode value had to move — the fill it inherited reads 3.71:1 as
    text — and the obvious lighter amber to reach for is --engine-claude, which
    already colours task names two lines above the button. Landing on it would
    make the button read as another Claude-coloured word.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for scheme, values in (("light", light), ("dark", dark)):
        assert values["--act-tap"] != values["--engine-claude"], (
            f"{scheme}: Tap's ink is the backend colour, {values['--act-tap']}"
        )


def test_a_hidden_ask_bar_is_really_hidden():
    """``.ask-bar`` is display:flex, which beats the ``hidden`` attribute.

    Without an explicit rule the bar would be permanently on screen offering to
    quote nothing. Nothing in the Python suite renders CSS, so assert the rule
    itself; the browser check that catches it for real needs a browser.
    """
    css = web.read_asset("app.css").decode()
    assert re.search(r"\.ask-bar\[hidden\]\s*\{\s*display:\s*none", css), (
        "a hidden ask bar would still be laid out"
    )


def test_the_clear_button_sits_inside_the_message_box():
    """It overlays the box's corner rather than taking a slot in the row.

    Three declarations make that work together, and any one of them alone is
    the wrong layout: the wrapper establishes the positioning context, the
    button is taken out of flow, and the box reserves room on its right so the
    text does not run underneath. There is no layout engine in the Python
    suite, so the declarations are asserted; a browser checks the geometry.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()

    assert '<div class="composer-field">' in js, "the box is no longer wrapped"

    field = re.search(r"\.composer-field \{(.*?)\}", css, re.S)
    assert field, "the field wrapper is not styled"
    assert "position: relative" in field.group(1), (
        "without a positioning context the button escapes to the page corner"
    )

    button = re.search(r"^\.btn-clear \{(.*?)\}", css, re.S | re.M)
    assert button, "the clear button is not styled"
    assert "position: absolute" in button.group(1)

    textarea = re.search(r"\.composer textarea \{(.*?)\}", css, re.S)
    assert textarea, "the message box is not styled"
    assert "padding-right" in textarea.group(1), (
        "text would run underneath the clear button"
    )


def test_a_disabled_primary_button_goes_grey_rather_than_faint():
    """Fading the accent leaves a pale blue, which still reads as the blue button.

    The generic disabled rule only drops opacity; over the composer's backdrop
    that renders the accent as roughly #8ab2e2 — recognisably "the blue button,
    badly printed" — which invites the tap it is about to refuse. A neutral fill
    says unavailable. The rule has to come after the generic one: both are a
    class plus an attribute, so source order alone decides which wins.
    """
    css = web.read_asset("app.css").decode()

    rule = re.search(r"\.btn-primary\[disabled\] \{(.*?)\}", css, re.S)
    assert rule, "a disabled primary button is still only faded"
    body = rule.group(1)
    assert "background: var(--bg-sunken)" in body
    assert "color: var(--text-dim)" in body
    assert "opacity: 1" in body, (
        "without this the neutral fill is faded on top of being neutral"
    )
    assert css.index(".btn-primary[disabled]") > css.index(".btn[disabled]"), (
        "the generic faded rule wins on source order, so the button stays blue"
    )


def test_the_composer_ships_both_buttons_already_disabled():
    """The markup's own default has to be the safe one.

    A freshly rendered composer is always empty, so neither button should be
    live in the HTML that produces it. ``syncComposer`` sets them a moment
    later either way, which is exactly why this is worth pinning: nothing about
    the rendered result would change if the attributes were dropped, right up
    until that call moves behind an await or throws, and then the first frame
    offers a blue Send over an empty box.
    """
    js = web.read_asset("app.js").decode()

    for control in ('id="send"', 'id="clear-reply"'):
        tag = re.search(rf"<button[^>]*{re.escape(control)}[^>]*>", js)
        assert tag, f"{control} is no longer rendered"
        assert "disabled" in tag.group(0), (
            f"{control} ships enabled over an empty box"
        )


def test_the_composer_buttons_share_one_test_for_an_empty_draft():
    """Send and clear must agree on what counts as nothing.

    Whitespace is not a message and is not worth clearing, so both turn on the
    trimmed value. Two separate conditions would be free to drift — which is
    exactly how Tap and Done came apart on the card.
    """
    js = web.read_asset("app.js").decode()

    sync = re.search(r"const syncComposer = \(\) => \{(.*?)\n    \};", js, re.S)
    assert sync, "the composer no longer derives its state in one place"
    body = sync.group(1)

    assert body.count("replyBox.value.trim()") == 1, (
        "the emptiness test is computed more than once, so the buttons can disagree"
    )
    assert "clearBtn.disabled = !hasDraft" in body
    assert "sendBtn.disabled = !hasDraft" in body


def test_the_clear_button_is_out_of_sight_while_there_is_nothing_to_clear():
    """A text field's clear control appears only once there is text.

    It is hidden rather than merely dimmed, which is only affordable because it
    is positioned: as a sibling in the row this would have shifted the layout
    on the first keystroke. The rule has to come after the generic disabled
    rule, since both are one class plus one attribute — equal specificity, so
    source order decides which opacity wins.
    """
    css = web.read_asset("app.css").decode()

    rule = re.search(r"\.btn-clear\[disabled\] \{(.*?)\}", css, re.S)
    assert rule, "a disabled clear button is not hidden"
    assert "opacity: 0" in rule.group(1)
    assert "pointer-events: none" in rule.group(1), (
        "an invisible button that still takes taps is worse than a visible one"
    )
    assert css.index(".btn-clear[disabled]") > css.index(".btn[disabled]"), (
        "the generic disabled rule wins on source order, so the button stays dimly visible"
    )


def test_the_ask_bar_and_composer_dock_together():
    """They share one sticky container so the bar stacks above the composer.

    Sticky on each separately would let the bar slide underneath when it
    appears, which puts it behind the thing it is supposed to sit above.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()

    dock = re.search(r"\.dock \{(.*?)\}", css, re.S)
    assert dock, "the composer no longer has a docking container"
    assert "position: sticky" in dock.group(1)
    # Anchored to the bottom: of the screen with no keyboard, and of the
    # visible region above the keyboard when it is open (see trackKeyboard).
    assert "bottom: var(--kb, 0px)" in dock.group(1)

    composer = re.search(r"^\.composer \{(.*?)\}", css, re.S | re.M)
    assert composer, ".composer is not styled"
    assert "position: sticky" not in composer.group(1), (
        "the composer sticks on its own again, which lets the ask bar slide under it"
    )
    assert '<div class="dock">' in js


def test_the_ask_bar_only_quotes_from_message_bodies():
    """Both ends of the selection are checked, not just where it started."""
    js = web.read_asset("app.js").decode()
    assert "inMessage(sel.anchorNode) && inMessage(sel.focusNode)" in js, (
        "a selection running out of a message would be quoted anyway"
    )


def test_the_web_app_carries_no_inline_styles():
    """Styling belongs in the stylesheet, where the schemes can both reach it.

    An inline rule cannot be overridden by the dark-mode block and does not
    show up in any of the layout assertions here, so it is the one place a
    sizing mistake can hide.
    """
    js = web.read_asset("app.js").decode()
    assert 'style="' not in js, "a style attribute is back in the markup"


def test_the_settings_checkbox_is_big_enough_to_hit():
    """The browser default is a ~13px square, well under the 44px guidance.

    This used to be an inline style; moving it to the stylesheet is what makes
    it assertable at all.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\.checkbox \{(.*?)\}", css, re.S)
    assert rule, "the checkbox has no sizing rule"
    sizes = [int(v) for v in re.findall(r"(?:width|height):\s*(\d+)px", rule.group(1))]
    assert len(sizes) == 2, f"expected a width and a height, got {sizes}"
    assert all(size >= 24 for size in sizes), f"checkbox is {sizes}px"


def test_the_card_actions_sit_two_to_a_row():
    """Four buttons in one row squeezed every label to fit a 360px screen.

    Two to a row gives each the width a glyph and a label want, and keeps
    every target 44px tall. A closed card has three — its way back where Tap
    and Done were — and three fit one row at any phone width, which is also
    what keeps the way back beside Details, where it was put on purpose. The
    three-column rule is keyed on the revive button being present rather than
    on a status name, so the CSS follows TERMINAL_STATUSES without naming it.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\n\.row-actions \{(.*?)\}", css, re.S)
    assert rule, "the card actions have no layout rule"
    assert "display: grid" in rule.group(1), "the actions are no longer a grid"
    assert re.search(r"grid-template-columns:\s*1fr 1fr;", rule.group(1)), (
        "the live card no longer lays its four buttons out two by two"
    )
    closed = re.search(r"\n\.row-actions:has\(\.act-revive\) \{(.*?)\}", css, re.S)
    assert closed, "a closed card's three buttons have no single-row rule"
    columns = re.search(r"grid-template-columns:\s*([^;]+);", closed.group(1))
    assert columns and len(columns.group(1).split()) == 3, (
        f"a closed card's row is not three columns: {columns and columns.group(1)}"
    )


def test_the_done_button_posts_to_a_route_the_server_serves():
    """A renamed route would leave the button posting into a 404."""
    js = web.read_asset("app.js").decode()
    assert "/done`" in js, "the card's Done button no longer posts to /done"
    assert (
        "POST", r"^/tasks/([^/]+)/done$", "handle_task_done",
    ) in ROUTES


def test_the_back_control_is_big_enough_to_aim_at():
    """A single narrow glyph is the one mark that can be too small to hit.

    Its tap target was already the 44px minimum when it was still hard to use —
    the target was fine, the glyph was not. Nothing behavioural would notice a
    revert: a smaller chevron still renders and still works.
    """
    js = web.read_asset("app.js").decode()
    css = web.read_asset("app.css").decode()

    backs = re.findall(r'<button class="([^"]*)" id="back"', js)
    assert backs, "no back button found"
    for classes in backs:
        assert "btn-back" in classes, f"a back button is missing btn-back: {classes}"
        # btn-sm is what made it small in the first place.
        assert "btn-sm" not in classes, f"a back button is still small: {classes}"

    rule = re.search(r"\.btn-back \{(.*?)\}", css, re.S)
    assert rule, ".btn-back is not styled"
    size = re.search(r"font-size:\s*(\d+)px", rule.group(1))
    assert size and int(size.group(1)) >= 24, (
        f"back glyph is {size.group(1) if size else 'unset'}px; too small to aim at"
    )
    assert "min-height: var(--tap)" in rule.group(1)
    assert "width: var(--tap)" in rule.group(1)


def test_the_conversation_asks_the_server_for_a_bounded_tail():
    """The reveal rule is the server's, not a second implementation here."""
    js = web.read_asset("app.js").decode()
    assert "/tail?n=${state.detailShown}" in js


def test_the_working_duration_is_measured_from_when_the_task_started_working():
    """created_at would count time spent queued or in an earlier status."""
    js = web.read_asset("app.js").decode()
    assert "secondsSince(task.status_changed_at)" in js


# ── the max-model tag (FABLE / ASTRA) ───────────────────────────────────

def test_the_max_tag_is_the_apps_red_and_legible_in_both_schemes():
    """Bold red text beside the status pill, as `ilan ls` prints it.

    Held to --danger rather than to a literal so it lightens in dark mode with
    every other red: a dark red kept dark sits at 3.0:1 on a dark card, under
    the 4.5:1 that eleven-pixel text needs. The contrast is asserted directly
    in both schemes rather than trusted to the variable, since --danger was
    tuned for larger text and could move.

    One rule serves every backend's tag, so this covers all of them: a
    per-backend colour here would only repeat what the name's colour above
    already says.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    rule = re.search(r"\n\.max-tag \{(.*?)\}", css, re.S)
    assert rule, "the max-model tag has no rule"
    assert "color: var(--danger)" in rule.group(1), "the tag is not the app's red"
    assert "background" not in rule.group(1), (
        "a filled red tag beside a filled status pill reads as a second status"
    )

    for scheme, values in (("light", light), ("dark", dark)):
        ink, card = values["--danger"], values["--bg-elevated"]
        assert _contrast(ink, card) >= 4.5, (
            f"{scheme}: the tag is {ink} on {card}, only {_contrast(ink, card):.2f}:1"
        )
        r, g, b = (int(ink[i:i + 2], 16) for i in (1, 3, 5))
        assert r > g and r > b, f"{scheme}: --danger is {ink}, which is not a red"


def test_the_max_tag_survives_collapsing():
    """Which tasks are burning the expensive model is worth knowing from the
    list, and most of the list is only ever seen collapsed.

    So the tag is not a .meta-detail — that class is exactly the set of things
    a collapsed card hides — and no rule hides it by name either.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()

    assert ".card.collapsed .max-tag" not in css, "the tag is hidden when collapsed"
    tag = re.search(r"task\.max_tag \? `(<span[^>]*>)", js)
    assert tag, "the card no longer renders the tag the server sends"
    assert "meta-detail" not in tag.group(1), (
        "the tag carries the class that collapsing hides"
    )
    assert 'class="max-tag"' in tag.group(1)


def test_the_card_no_longer_names_the_backend():
    """The task name is coloured by backend, so the word repeated the colour.

    Checked on the meta row rather than the file: the engine class on the name
    is the reason removing the word is safe, and it must stay.
    """
    js = web.read_asset("app.js").decode()
    row = js.split("function taskRow")[1].split("\n}\n")[0]

    assert "task.engine" not in row, "the card still spells out the backend"
    assert "engineClass(task)" in row, "the name is no longer coloured by backend"


# ── the reasoning level ─────────────────────────────────────────────────

def _level_inks(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """Level → the colour it is drawn in, as light mode and dark mode resolve it.

    Two of the three are references to colours the app already spends, which
    ``_scheme_values`` does not follow, so they are resolved here the way the
    cascade resolves them: through each scheme's own value of the referent.
    """
    light, dark = _scheme_values(css)
    root = re.search(r":root \{(.*?)\n\}", css, re.S)
    assert root
    refs = dict(re.findall(r"(--rl-[a-z]+):\s*var\((--[a-z-]+)\);", root.group(1)))
    resolve = lambda values, var: values[refs[var]] if var in refs else values[var]  # noqa: E731
    return (
        {level: resolve(light, f"--rl-{level}") for level in REASONING_LEVELS},
        {level: resolve(dark, f"--rl-{level}") for level in REASONING_LEVELS},
    )


def _hue(colour: str) -> float:
    r, g, b = (int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    return colorsys.rgb_to_hls(r, g, b)[0] * 360


def test_the_levels_are_the_ones_the_server_accepts():
    """The sheet offers these and the card draws these, so a level added on
    the server and missed here would be one the app can neither show nor set."""
    js = web.read_asset("app.js").decode()
    match = re.search(r"const REASONING_LEVELS = \[([^\]]*)\];", js)
    assert match, "the app no longer declares its reasoning levels"
    assert tuple(re.findall(r"'([a-z]+)'", match.group(1))) == REASONING_LEVELS


def test_each_level_takes_its_colour_from_its_own_variable():
    css = web.read_asset("app.css").decode()
    for level in REASONING_LEVELS:
        assert f".rl-{level} {{ color: var(--rl-{level}); }}" in css, (
            f"{level} is no longer drawn in --rl-{level}"
        )


def test_max_and_low_reuse_the_colours_that_already_mean_them():
    """Referenced rather than copied, so the pair cannot drift apart.

    Max is the red of the FABLE / ASTRA tag — the mark for a task on the
    expensive setting, and the same red the terminal draws both in. Low is
    AGENT FINISHED's green, which is the terminal's plain green as well.
    """
    css = web.read_asset("app.css").decode()
    assert "--rl-max: var(--danger);" in css
    assert "--rl-low: var(--st-finished);" in css


def test_every_level_is_legible_in_both_schemes():
    """Twelve-pixel text on the card, and in the conversation page's header,
    which sits on the page's own grey rather than on the card."""
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    inks = dict(zip(("light", "dark"), _level_inks(css)))
    for scheme, values in (("light", light), ("dark", dark)):
        for level, ink in inks[scheme].items():
            for surface in ("--bg-elevated", "--bg"):
                ground = values[surface]
                assert _contrast(ink, ground) >= 4.5, (
                    f"{scheme}: {level} is {ink} on {surface} {ground}, "
                    f"only {_contrast(ink, ground):.2f}:1"
                )


def test_the_levels_are_green_yellow_and_red():
    """What `ilan ls` prints them in, checked as properties of the colours so a
    shade can move without the test caring, but a hue cannot."""
    css = web.read_asset("app.css").decode()
    for scheme, inks in zip(("light", "dark"), _level_inks(css)):
        for level, want in (("low", (100, 150)), ("medium", (45, 65)), ("max", (-10, 10))):
            hue = _hue(inks[level])
            hue = hue - 360 if hue > 180 and want[0] < 0 else hue
            assert want[0] <= hue <= want[1], (
                f"{scheme}: {level} is {inks[level]}, hue {hue:.0f}deg, "
                f"outside {want[0]}..{want[1]}"
            )


def test_the_yellow_stays_off_the_oranges_it_sits_beside():
    """A Claude task's name above it is orange, and the card's Tap button is
    amber. A yellow that drifted toward either would read as one of them."""
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    for scheme, values, inks in zip(("light", "dark"), (light, dark), _level_inks(css)):
        for neighbour in ("--engine-claude", "--act-tap"):
            gap = abs(_hue(inks["medium"]) - _hue(values[neighbour]))
            assert gap >= 8, (
                f"{scheme}: medium {inks['medium']} is only {gap:.0f}deg from "
                f"{neighbour} {values[neighbour]}"
            )


def test_the_level_is_a_line_of_its_own_in_the_meta_rows_grey():
    """"Reasoning: low" right beneath the status: its own line, at the meta
    row's size and in its grey, with only the level's name coloured and a
    little heavier so it reads as the line's value."""
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\n\.row-reasoning \{(.*?)\}", css, re.S)
    assert rule, "the reasoning line has no rule"
    for prop in ("display: block", "font-size: 12px", "color: var(--text-dim)"):
        assert prop in rule.group(1), f"the reasoning line lost {prop}"
    assert ".row-reasoning > span { font-weight: 600; }" in css
    # The unlit levels of the ladder: grey (inherited) and not bold.
    assert ".row-reasoning > .rl-off { font-weight: 400; }" in css
    assert ".rl-off {" not in css.replace(".row-reasoning > .rl-off {", ""), "unlit levels got a colour"


def test_a_collapsed_card_drops_the_level_line():
    """Asked for explicitly: the line is on an expanded card and the task's
    page, not on a collapsed card. It is hidden by the same rule that hides the
    summary and the note, so it cannot come back on its own while they stay
    hidden — and it is the card's rule, so the task page keeps its line."""
    css = web.read_asset("app.css").decode()
    rule = re.search(r"((?:\.card\.collapsed \.[a-z-]+,\s*)+\.card\.collapsed \.[a-z-]+) \{\s*display: none;", css)
    assert rule, "the collapsed card's hide rule is gone"
    assert ".card.collapsed .row-reasoning" in rule.group(1), "a collapsed card shows the reasoning line"
    assert ".hdr-sub.row-reasoning { display: none" not in css


# ── the collapsed card ──────────────────────────────────────────────────

def test_a_collapsed_card_hides_the_summary_and_the_metadata():
    """The collapsed view is defined by CSS, so assert the rules exist.

    A collapsed card shows the pin, alias, name, unread marker, status and the
    max-model tag. The summary, the note, the reasoning line and the age are
    what it drops, hidden by class rather than by a second rendering path — so
    losing one of these selectors would quietly put the detail back.
    """
    css = web.read_asset("app.css").decode()

    for selector in (
        ".card.collapsed .row-sum",
        ".card.collapsed .row-notes",
        ".card.collapsed .row-reasoning",
        ".card.collapsed .meta-detail",
    ):
        assert selector in css, f"{selector} is no longer hidden when collapsed"

    # The status must NOT be hidden: it is one of the things that stay, and it
    # carries the WORKING duration with it.
    assert ".card.collapsed .status" not in css

    # Nor the sleep suffix. This departs from `ls -c`, which omits it: most of
    # the list is only ever seen collapsed on a phone, and whether an agent is
    # asleep is worth knowing without expanding the card first.
    assert ".card.collapsed .sleep" not in css, (
        "the sleep suffix is hidden again when collapsed"
    )

    # Three buttons on every collapsed card would undo the density that
    # collapsing by default exists to provide.
    assert ".card.collapsed .row-actions { display: none; }" in css


def test_the_summary_is_not_truncated_on_an_expanded_card():
    """The one-liner may already have been shortened upstream.

    Clamping it here truncated a second time, cutting the tail off a sentence
    that was meant to be complete. The summary only renders on an expanded
    card, so there is nothing for a clamp to buy.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\.row-sum \{(.*?)\}", css, re.S)
    assert rule, ".row-sum is not styled"
    assert "line-clamp" not in rule.group(1), "the summary is clamped again"
    assert "-webkit-box" not in rule.group(1), "the summary is clamped again"


def test_the_card_body_is_the_toggle():
    """The row itself carries the toggle, rather than a separate chevron."""
    js = web.read_asset("app.js").decode()
    assert 'data-toggle="${esc(task.name)}"' in js


# ── reopening a closed task ─────────────────────────────────────────────

def _revive_actions() -> dict[str, str]:
    """The closed status → endpoint pairs the revive button is built from."""
    js = web.read_asset("app.js").decode()
    table = re.search(r"const REVIVE_ACTIONS = \{(.*?)\n\};", js, re.S)
    assert table, "REVIVE_ACTIONS is gone; the revive button has no source"
    return dict(re.findall(r"([A-Z_]+): \{ choice: '([a-z]+)'", table.group(1)))


def test_each_closed_status_is_reopened_by_its_own_endpoint():
    """The server refuses a mismatch, so one generic button would not do.

    ``undone`` only accepts a DONE task and ``undiscard`` only a DISCARDED one,
    so a single endpoint would work for half the closed tasks and 409 for the
    rest. Deriving the expected set from ``TaskStatus`` means adding a closed
    status to the enum without giving the web app a way back fails here.
    """
    closed = {TaskStatus.DONE.value, TaskStatus.DISCARDED.value}
    assert _revive_actions() == {"DONE": "undone", "DISCARDED": "undiscard"}
    assert set(_revive_actions()) == closed


def test_every_way_back_has_a_label_the_card_has_room_for():
    """The card shares its row with Details, and the sentence the conversation
    uses wrapped there. Each entry carries a short form, and the card posts to
    the same choice the long form does — one table, two widths."""
    js = web.read_asset("app.js").decode()
    table = re.search(r"const REVIVE_ACTIONS = \{(.*?)\n\};", js, re.S).group(1)
    entries = re.findall(r"([A-Z_]+): \{ choice: '([a-z]+)', label: '([^']+)', short: '([^']+)' \}", table)
    assert {e[0] for e in entries} == set(_revive_actions()), (
        "an entry is missing its short label, or the fields are out of order"
    )
    for status, choice, label, short in entries:
        assert label.startswith(short), f"{status}: '{short}' is not the start of '{label}'"
        assert " " not in short, f"{status}: the card label '{short}' is more than one word"

    handler = re.search(r"async function reviveFromCard\(name\) \{(.*?)\n\}", js, re.S)
    assert handler, "the card has no revive handler"
    assert "/${revive.choice}`" in handler.group(1), (
        "the card posts somewhere other than the choice the table names"
    )
    assert "refreshListAfterChange()" in handler.group(1), (
        "a reopened task would keep showing as closed until the next poll"
    )
    assert "askConfirm" not in handler.group(1), (
        "reopening now asks first, unlike the same button in the conversation"
    )


def test_the_way_back_is_quiet_and_legible():
    """Accent ink, not a fill: Details stays the one filled button, and a
    reopen points the same way Details does — back in."""
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    rule = re.search(r"\n\.act-revive \{(.*?)\}", css, re.S)
    assert rule, "no rule for the card's revive button"
    assert "color: var(--accent)" in rule.group(1)
    assert "background" not in rule.group(1)
    for scheme, values in (("light", light), ("dark", dark)):
        ink, card = values["--accent"], values["--bg-elevated"]
        assert _contrast(ink, card) >= 4.5, f"{scheme}: {_contrast(ink, card):.2f}:1"


def test_the_revive_buttons_post_to_routes_the_server_actually_serves():
    """A renamed route would leave the button posting into a 404.

    Nothing else would notice: the button still renders, the tap still fires,
    and the failure only shows up as a toast on a phone.
    """
    served = {pattern for method, pattern, _ in ROUTES if method == "POST"}
    for status, choice in _revive_actions().items():
        assert rf"^/tasks/([^/]+)/{choice}$" in served, (
            f"the web app posts /{choice} for a {status} task, "
            "which the server does not route"
        )


def test_the_statuses_treated_as_closed_are_the_ones_with_a_way_back():
    """One table feeds both, so the page cannot hide the composer from a task
    it then offers no button to."""
    js = web.read_asset("app.js").decode()
    assert "new Set(Object.keys(REVIVE_ACTIONS))" in js, (
        "TERMINAL_STATUSES is no longer derived from REVIVE_ACTIONS"
    )


def test_the_revive_button_fills_the_bar_it_sits_in():
    """It is alone in a flex row, so without this it shrinks to its label."""
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\.composer \.btn-revive \{(.*?)\}", css, re.S)
    assert rule, "the revive button has no layout rule in the composer bar"
    assert "flex: 1" in rule.group(1)


def test_web_app_does_not_show_task_cost():
    """Cost is deliberately absent from the web UI.

    The API still returns ``cost_usd`` and ``ilan ls`` still shows it — this is
    a front-end decision, not a data change. Asserting it here means a future
    edit that reintroduces a cost field is caught in review rather than
    quietly appearing on a phone screen.
    """
    js = web.read_asset("app.js").decode()
    for token in ("cost_usd", "fmtCost"):
        assert token not in js, f"{token} is back in the web app"


def test_app_assets_are_revalidated(ilan_server: IlanServer):
    # A cached asset must not outlive an upgrade of the server serving it.
    assert _raw(ilan_server, "/app/app.js").getheader("Cache-Control") == "no-cache"


def test_unknown_asset_is_404(ilan_server: IlanServer):
    resp = _raw(ilan_server, "/app/does-not-exist.js")
    assert resp.status == 404


def test_traversal_via_url_is_404(ilan_server: IlanServer):
    for path in ("/app/../server.py", "/app/../../ilan/server.py"):
        resp = _raw(ilan_server, path)
        body = resp.read()
        assert resp.status == 404, path
        assert b"IlanServer" not in body, path


# ── canned messages ─────────────────────────────────────────────────────

def test_canned_messages_match_the_shared_constants(ilan_server: IlanServer):
    resp = _raw(ilan_server, "/canned-messages")
    assert resp.status == 200
    payload = json.loads(resp.read())
    # The web app's tap/cancel buttons must send byte-identical text to what
    # `ilan tap` / `ilan cancel` send, or the two front ends diverge.
    assert payload == {"tap": TAP_MESSAGE, "cancel": CANCEL_MESSAGE}


def _mix(fg: str, bg: str, pct: float) -> str:
    """*pct* of *fg* composited over *bg*, as ``color-mix`` would."""
    return "#" + "".join(
        f"{round(pct * int(fg[i:i + 2], 16) + (1 - pct) * int(bg[i:i + 2], 16)):02x}"
        for i in (1, 3, 5)
    )


def test_a_task_name_in_a_toast_is_set_as_code():
    """The toast is an inverted pill, so the message styling does not fit it.

    ``.md code`` uses a fixed light background, which on a dark pill would be
    the wrong tone entirely. The toast's chip is a wash of its own text colour
    instead, so one rule covers both schemes and the error variant.
    """
    css = web.read_asset("app.css").decode()

    rule = re.search(r"\.toast code \{(.*?)\}", css, re.S)
    assert rule, "a task name in a toast is no longer set apart"
    assert "currentColor" in rule.group(1), (
        "the chip uses a fixed colour, which cannot suit both pill and error pill"
    )
    # The toast breaks long words anywhere, so a long name splits across lines.
    # Without this the chip is one box torn in half rather than two boxes.
    assert "box-decoration-break: clone" in rule.group(1)
    assert "-webkit-box-decoration-break: clone" in rule.group(1), (
        "Safari still needs the prefix, and Safari is the target"
    )


def test_the_toast_chip_does_not_swallow_its_own_label():
    """Washing the background toward the text colour costs label contrast.

    The chip is drawn *from* the label's colour, so the stronger it is the less
    the label stands out on it. Computed for both schemes at whatever
    percentage is declared, so tuning the chip up later is checked rather than
    just allowed.

    Only the ordinary pill is checked. The error pill is a separate matter: its
    label is white on --danger, which is already 2.78:1 in dark mode before any
    chip exists, and no task name is put into an error toast.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    rule = re.search(r"\.toast code \{(.*?)\}", css, re.S)
    assert rule, "the toast chip is not styled"
    pct = re.search(r"currentColor\s+(\d+)%", rule.group(1))
    assert pct, "the chip's strength is not declared as a percentage"
    strength = int(pct.group(1)) / 100

    for scheme, values in (("light", light), ("dark", dark)):
        # The pill inverts the page: its background is the text colour and its
        # own text is the page background.
        pill, label = values["--text"], values["--bg"]
        chip = _mix(label, pill, strength)
        assert _contrast(label, chip) >= 4.5, (
            f"{scheme}: a name on the chip is {_contrast(label, chip):.2f}:1 "
            f"({label} on {chip}) at {pct.group(1)}%"
        )


def test_the_list_header_shows_the_app_icon():
    """The page a phone opens should look like the thing that was tapped.

    The src is checked against what actually ships: a renamed or dropped icon
    does not throw, it renders a broken-image glyph, which no behavioural test
    would notice. It is also checked to be relative — an absolute path would
    bake in the mount point, which is the one thing the whole front end avoids
    so that it works unchanged behind any prefix.
    """
    js = web.read_asset("app.js").decode()

    tag = re.search(r"<img class=\"hdr-logo\"[^>]*>", js)
    assert tag, "the list header no longer shows the app icon"

    src = re.search(r'src="([^"]+)"', tag.group(0))
    assert src, "the header logo has no source"
    assert not src.group(1).startswith(("/", "http")), (
        f"{src.group(1)} is absolute, which assumes where the app is mounted"
    )
    assert web.read_asset(src.group(1)) is not None, (
        f"the header points at {src.group(1)}, which is not shipped"
    )

    assert 'alt=""' in tag.group(0), (
        "the icon needs empty alt text: the word beside it already names the app, "
        "so anything else has a screen reader announce it twice"
    )


def test_the_header_logo_holds_its_shape():
    """It shares a flex row with the title and three controls.

    Without flex:none it is the one item in that row that will happily squash
    when a long header runs out of width, and a squashed portrait looks like a
    rendering fault rather than a smaller logo.
    """
    css = web.read_asset("app.css").decode()

    rule = re.search(r"\.hdr-logo \{(.*?)\}", css, re.S)
    assert rule, "the header logo is not styled"
    body = rule.group(1)
    assert "flex: none" in body

    width = re.search(r"width:\s*(\d+)px", body)
    height = re.search(r"height:\s*(\d+)px", body)
    assert width and height, "the logo has no explicit size"
    assert width.group(1) == height.group(1), (
        f"the logo is {width.group(1)}x{height.group(1)}, but the icon is square"
    )


def test_only_the_wordmark_is_dropped_on_a_very_narrow_phone():
    """The list header holds four controls now, and 320px cannot fit them all.

    The title is ``flex: 1``, so it is what absorbs a shortfall — it ellipsises
    and then collapses to nothing, which reads as a rendering fault. The word is
    dropped deliberately instead, since the icon beside it already says it.

    The scoping is the part worth guarding. ``.hdr-title`` also carries the task
    name in a conversation header and the page name everywhere else; hiding
    *that* on a narrow phone would leave a task's page with no title at all,
    and nothing else in the suite looks at a 320px viewport.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()

    query = re.search(
        r"@media \(max-width:\s*(\d+)px\) \{(.*?)\n\}", css, re.S,
    )
    assert query, "nothing adapts the header to a narrow phone"
    assert ".hdr-wordmark" in query.group(2), (
        f"the narrow-phone rule targets something else: {query.group(2).strip()}"
    )
    assert not re.search(r"\.hdr-title\s*[,{]", query.group(2)), (
        "the rule hides every header title, not just the list's wordmark"
    )

    # Only the list's own title carries the class, so only it can be dropped.
    holders = re.findall(r'class="hdr-title([^"]*)"', js)
    assert holders, "no header titles found"
    assert sum("hdr-wordmark" in h for h in holders) == 1, (
        f"expected exactly one wordmark among the header titles, got {holders}"
    )
    assert re.search(r'class="hdr-title hdr-wordmark">ilan<', js), (
        "the wordmark class is not on the word it is meant to drop"
    )


def test_the_tap_action_is_still_the_warm_one():
    """Tap has been the yellow one across several rounds of this, so the hue is
    held even though the treatment that carried it is gone.

    Asserted as a property rather than against a literal, since the exact value
    differs per scheme and has moved more than once: warm means the red channel
    leads and the blue trails. Nothing else would catch a drift — a cool grey
    of the same lightness passes every contrast check in this file.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for scheme, values in (("light", light), ("dark", dark)):
        ink = values["--act-tap"]
        r, g, b = (int(ink[i:i + 2], 16) for i in (1, 3, 5))
        assert r > g > b, (
            f"{scheme}: --act-tap is {ink}, which is not a warm colour any more"
        )


def test_the_close_action_is_not_green():
    """Asked for explicitly, so it is worth being unable to drift back.

    Checked as a property of the colour rather than against the old literal:
    green is where the green channel leads, and any of the greens this used to
    be would trip it. The hue is constrained anyway — the status palette
    already spends cyan, coral, green, sage, grey and lavender — but "not
    green" is the part that was asked for.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)

    for scheme, values in (("light", light), ("dark", dark)):
        ink = values["--act-done"]
        r, g, b = (int(ink[i:i + 2], 16) for i in (1, 3, 5))
        assert not (g > r and g > b), (
            f"{scheme}: --act-done is {ink}, whose green channel leads — "
            "it is a green again"
        )

# ── motion ──────────────────────────────────────────────────────────────

def _reduced_motion_block(css: str) -> str:
    """The body of the ``prefers-reduced-motion: no-preference`` block."""
    start = css.index("@media (prefers-reduced-motion: no-preference) {")
    depth, i = 0, start
    while True:
        if css[i] == "{":
            depth += 1
        elif css[i] == "}":
            depth -= 1
            if depth == 0:
                return css[start:i + 1]
        i += 1


def test_every_animation_is_opt_out_for_reduced_motion():
    """A reader who has asked for less motion gets the same app with the
    entrances cut. That is only true if every ``animation:`` is declared
    inside the no-preference block — one outside it would play regardless."""
    css = web.read_asset("app.css").decode()
    block = _reduced_motion_block(css)
    assert block.count("animation:") >= 5, "the motion block lost its animations"
    outside = css.replace(block, "")
    assert "animation:" not in outside, (
        "an animation is declared outside the reduced-motion guard"
    )
    assert "transition:" not in outside.replace("transition: none", ""), (
        "a transition is declared outside the reduced-motion guard"
    )


def test_animations_touch_only_what_the_compositor_can_move():
    """Opacity and transform are painted once and moved by the compositor;
    anything else re-lays-out the page every frame, which on a phone is the
    stutter this PR exists to remove."""
    css = web.read_asset("app.css").decode()
    frames = re.findall(r"@keyframes [\w-]+ \{(.*?)\n\}", css, re.S)
    assert len(frames) >= 5, f"expected the motion keyframes, found {len(frames)}"
    for body in frames:
        props = set(re.findall(r"([a-z-]+):", body))
        assert props <= {"opacity", "transform"}, f"a keyframe animates {props - {'opacity', 'transform'}}"


def test_no_entrance_takes_longer_than_a_glance():
    css = web.read_asset("app.css").decode()
    durations = [int(ms) for ms in re.findall(r"animation: [\w-]+ (\d+)ms", css)]
    assert durations, "no animation declares a duration"
    assert max(durations) <= 300, f"an entrance lasts {max(durations)}ms"
    js = web.read_asset("app.js").decode()
    for ms in re.findall(r"duration: (\d+)", js):
        assert int(ms) <= 300, f"a scripted animation lasts {ms}ms"


def test_the_toast_keeps_its_centring_while_it_rises():
    """The toast is centred by a translateX in its base rule; a keyframe that
    set transform without it would snap the toast sideways as it appeared."""
    css = web.read_asset("app.css").decode()
    frames = re.search(r"@keyframes toast-in \{(.*?)\n\}", css, re.S)
    assert frames, "the toast has no entrance"
    for line in re.findall(r"transform: ([^;]+);", frames.group(1)):
        assert "translateX(-50%)" in line, f"a toast keyframe drops the centring: {line}"


def test_every_view_arrives_through_one_helper():
    """The entrance class lives on #app and is consumed by the first render
    after a navigation. That only holds if every write to #app goes through
    showView — a stray innerHTML write would either miss the entrance or, worse,
    leave the class in place for the next poll to replay."""
    js = web.read_asset("app.js").decode()
    assert js.count("$('#app').innerHTML") == 0, "a view is written to #app without showView"
    assert js.count("app.innerHTML = html;") == 1, "showView no longer writes the page"
    assert "state.entering = entranceFor(state.currentHash, hash);" in js, (
        "route() no longer decides how the view arrives"
    )
    show = re.search(r"function showView\(html, consume = true\) \{(.*?)\n\}", js, re.S)
    assert show and "if (consume) state.entering = null;" in show.group(1), (
        "the entrance is not consumed on render"
    )
    # The renders allowed to keep the entrance alive are the transient
    # placeholders: the one shown while the first list is fetched, and the one
    # shown while a task's page is. Both are replaced by the real view, which
    # is what animates in.
    assert js.count(", false);") == 2, (
        "something other than a loading placeholder declines to consume the entrance"
    )
    assert "Loading…</div>', false);" in js, "the list's placeholder is gone"
    assert "Loading ${esc(name)}…</div>`, false);" in js, "the task page's placeholder is gone"
    assert show.group(1).index("app.className") < show.group(1).index("app.innerHTML"), (
        "the class has to be on #app before the children are created, or they will not animate"
    )


def test_scripted_motion_is_guarded_for_browsers_and_readers_without_it():
    """The Web Animations calls have to survive an element with no animate()
    — the harness, and any browser that lacks it — and must stand down when
    the reader has asked for reduced motion."""
    js = web.read_asset("app.js").decode()
    for fn in ("animateHeight", "fadeOutAndRemove"):
        body = re.search(rf"function {fn}\(.*?\) \{{(.*?)\n\}}", js, re.S)
        assert body, f"{fn} is gone"
        assert "typeof el.animate !== 'function'" in body.group(1), f"{fn} does not guard animate()"
        assert "reduceMotion()" in body.group(1), f"{fn} ignores prefers-reduced-motion"
    assert "typeof matchMedia === 'function'" in js, "reduceMotion would throw where matchMedia is absent"
    assert "const close = (value) => { fadeOutAndRemove(backdrop); resolve(value); };" in js, (
        "a sheet's answer no longer resolves before its fade"
    )


# ── push notifications: the worker and the contract ─────────────────────

def test_the_service_worker_only_shows_notifications():
    """A worker that intercepted fetches and served from a cache would keep
    serving the previous version of the app after the server moved on — the
    exact staleness the app is built to avoid. So the worker may show a
    notification and open a task, and nothing else."""
    sw = web.read_asset("sw.js")
    assert sw is not None, "sw.js is not shipped"
    src = sw.decode()
    assert "addEventListener('push'" in src, "the worker does not handle push"
    assert "addEventListener('notificationclick'" in src, "a tapped notification would do nothing"
    assert "addEventListener('fetch'" not in src, "the worker intercepts fetches"
    assert "caches." not in src and "caches.open" not in src, "the worker caches"
    assert "showNotification(note.title" in src, "the title is not the server's"
    assert "body: note.body" in src, "the body is not the server's"
    assert "tag: note.tag" in src, "repeats would stack instead of replacing"
    assert "new URL('./' + hash, self.registration.scope)" in src, (
        "a tapped notification would open an absolute path, breaking a mounted app"
    )
    assert web.content_type("sw.js").startswith("text/javascript"), "the worker is not served as script"


def test_the_worker_is_registered_relatively_and_permission_comes_first():
    js = web.read_asset("app.js").decode()
    assert "navigator.serviceWorker.register('sw.js')" in js, "the worker is not registered relative to the app"
    assert "registerServiceWorker();" in js.split("(async function start()")[0][-200:], (
        "the worker is not registered at boot"
    )
    enable = re.search(r"async function enablePush\(\) \{(.*?)\n\}", js, re.S)
    assert enable, "enablePush is gone"
    body = enable.group(1)
    assert body.index("Notification.requestPermission()") < body.index("api.get('/push')"), (
        "the server is consulted before the permission prompt; iOS drops the user gesture"
    )
    assert "userVisibleOnly: true" in body
    assert "act('/push/subscribe', sub.toJSON()" in body, "the browser's subscription is not what is posted"


def test_the_badge_counts_what_is_waiting_and_is_guarded():
    js = web.read_asset("app.js").decode()
    fn = re.search(r"function updateBadge\(\) \{(.*?)\n\}", js, re.S)
    assert fn, "updateBadge is gone"
    assert "typeof navigator.setAppBadge !== 'function'" in fn.group(1), "the badge is not guarded"
    assert "t.needs_review && !TERMINAL_STATUSES.has(t.status)" in fn.group(1), (
        "the badge counts something other than open tasks waiting on you"
    )
    assert "updateBadge();" in js.split("function renderList()")[1].split("\n}\n")[0], (
        "the badge does not follow the list"
    )


# ── the note ────────────────────────────────────────────────────────────

def test_the_note_is_rendered_as_markdown_beside_the_card_body():
    """`ilan notes` gives a task a line the user writes, and the card renders
    it as Markdown â links, lists and code included â through the renderer
    the messages use, which escapes everything it did not produce itself.

    That is what puts the box beside the body button rather than inside it:
    a link or a list item cannot live inside a button, and a screen reader
    flattens a button's contents to its name. So the box follows the body and
    precedes the actions, and still hides with the summary when the card
    collapses. Rendered only when there is a note: an empty box under every
    card would say "no note" across a list where most tasks have none.
    """
    js = web.read_asset("app.js").decode()
    body = re.search(r'<button class="row" data-toggle=(.*?)</button>', js, re.S)
    assert body, "the card body is gone"
    assert "row-notes" not in body.group(1), "the note is back inside the body button"
    row = js.split("function taskRow")[1]
    between = re.search(r"</button>(.*?)<div class=\"row-actions\">", row, re.S)
    assert between, "nothing sits between the body and the actions"
    assert '`<div class="row-notes md">${MD.render(task.notes, { maths: false })}</div>`' in between.group(1), (
        "the note is not rendered as Markdown between the body and the actions"
    )
    assert "esc(task.notes)" not in js, "the note is escaped as plain text somewhere"
    assert re.search(r"\$\{task\.notes \? `<div class=\"row-notes md\">", js), (
        "the note box is drawn even when the task has no note"
    )
    css = web.read_asset("app.css").decode()
    assert ".card.collapsed .row-notes" in css, "the note no longer hides with the summary"
    ref = (Path(web.__file__).parent.parent.parent.parent / "docs" / "reference.md").read_text()
    row_doc = next(line for line in ref.splitlines() if line.startswith("| List |"))
    assert "rendered as Markdown" in row_doc, "the docs do not say the note is Markdown"


def test_the_note_box_sets_its_markdown_at_the_summarys_size():
    """The Markdown styles are shared with the message bubbles, which are set
    at 15px with document spacing. A note is a line or two, so in its box the
    text comes down to the summary's 14px, the spacing tightens, headings grow
    no bigger than the text, and emphasis is set upright â the box is already
    italic, so an italic word would vanish into it. Nothing is clamped, for
    the same reason the summary is not, and pre-wrap is gone: the renderer
    decides where lines break now, as it does in a message.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\n\.row-notes \{(.*?)\}", css, re.S)
    assert rule, ".row-notes is not styled"
    assert "line-clamp" not in rule.group(1) and "-webkit-box" not in rule.group(1), "the note is clamped"
    assert "white-space: pre-wrap" not in rule.group(1), (
        "pre-wrap fights the renderer, which already decides where lines break"
    )
    assert "overflow-wrap: anywhere" in rule.group(1), "an unbroken token can overflow the card"
    size = re.search(r"\n\.row-notes\.md \{(.*?)\}", css, re.S)
    assert size and "font-size: 14px" in size.group(1), (
        "the note's Markdown is set at the message size, not the summary's"
    )
    assert re.search(r"\n\.row-notes\.md em \{[^}]*font-style: normal", css), (
        "emphasis inside the italic box is invisible"
    )
    assert re.search(r"\n\.row-notes\.md > :last-child \{[^}]*margin-bottom: 0", css), (
        "the last block in the box keeps its bottom margin"
    )
    headings = re.search(
        r"\n\.row-notes\.md h3, \.row-notes\.md h4, \.row-notes\.md h5, \.row-notes\.md h6 \{(.*?)\}",
        css, re.S,
    )
    assert headings and "font-size: 14px" in headings.group(1), "a heading in a note grows past the text"


def test_the_note_is_no_louder_than_the_summary():
    """The agent's summary and the user's note matter equally, so the note
    takes the summary's ink and size exactly. A first version set it in full
    ink behind a dark bar, and it shouted the summary down. What tells the two
    apart is the shape — a box inside the card, asserted below — not a heavier
    treatment.
    """
    css = web.read_asset("app.css").decode()
    summary = re.search(r"\n\.row-sum \{(.*?)\}", css, re.S)
    note = re.search(r"\n\.row-notes \{(.*?)\}", css, re.S)
    assert summary and note, "the summary or the note is not styled"
    for prop in ("color", "font-size"):
        want = re.search(rf"{prop}:\s*([^;]+);", summary.group(1))
        got = re.search(rf"{prop}:\s*([^;]+);", note.group(1))
        assert want and got, f"{prop} is not set on both lines"
        assert got.group(1) == want.group(1), (
            f"the note's {prop} is {got.group(1)}, the summary's {want.group(1)}"
        )
    assert "font-weight" not in note.group(1), "the note is weighted differently"


def test_the_note_is_a_box_inside_the_card():
    """A box within the card, the way the card sits within the page: the page's
    own grey behind the app's hairline, with a radius a step inside the card's
    so it reads as nested rather than as a second card.

    --bg-sunken would be the obvious fill, but --text-dim has little room on
    it in light mode, 4.7:1 against the 4.5:1 a line of text needs — so the
    fill is its own variable, and its legibility is asserted in both schemes
    rather than trusted.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    rule = re.search(r"\n\.row-notes \{(.*?)\}", css, re.S)
    assert rule, ".row-notes is not styled"
    body = rule.group(1)
    assert "border: 1px solid var(--border)" in body, "the box has lost its hairline"
    assert "background: var(--bg-inset)" in body, "the box is no longer the inset tone"
    assert re.search(r"padding:\s*\d+px \d+px;", body), "the text sits on the box's edge"
    radius = re.search(r"border-radius:\s*(\d+)px;", body)
    assert radius, "the box has square corners"
    card_radius = re.search(r"--radius:\s*(\d+)px;", css)
    assert card_radius, "the card radius variable is gone"
    assert int(radius.group(1)) < int(card_radius.group(1)), (
        f"a {radius.group(1)}px radius inside a {card_radius.group(1)}px card reads as a "
        "second card rather than a box in it"
    )
    for scheme, values in (("light", light), ("dark", dark)):
        ink, fill = values["--text-dim"], values["--bg-inset"]
        assert _contrast(ink, fill) >= 4.5, (
            f"{scheme}: the note is {ink} on {fill}, only {_contrast(ink, fill):.2f}:1"
        )
        assert fill != values["--bg-elevated"], f"{scheme}: the box is the card's own colour"


def test_the_note_is_set_in_italics():
    """The user's own words, set the way a line in another voice is set within
    running text. Italics tell the note from the summary above it without
    making either louder — the two share ink and size — so the summary has to
    stay upright for the contrast to exist at all.
    """
    css = web.read_asset("app.css").decode()
    note = re.search(r"\n\.row-notes \{(.*?)\}", css, re.S)
    summary = re.search(r"\n\.row-sum \{(.*?)\}", css, re.S)
    assert note and summary, "the note or the summary is not styled"
    # The last declaration is the one that wins, so that is the one asserted:
    # an italic line followed by a normal one renders upright.
    slants = re.findall(r"font-style:\s*([a-z]+);", note.group(1))
    assert slants and slants[-1] == "italic", f"the note renders {slants[-1] if slants else 'upright'}"
    assert "font-style" not in summary.group(1), "the summary is slanted too, so nothing tells them apart"


def test_the_note_button_ink_is_neutral_and_reads_as_secondary():
    """Neutral on purpose: the card's quiet actions already spend an amber and
    a rose, and the light red the CLI prints notes in would sit at the hue of
    --danger and the NEEDS ATTENTION pill on this same card. A step darker
    than --text-dim, so a quiet button drawn in it reads as secondary rather
    than as disabled.
    """
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    for scheme, values in (("light", light), ("dark", dark)):
        ink, card, dim = values["--act-notes"], values["--bg-elevated"], values["--text-dim"]
        r, g, b = (int(ink[i:i + 2], 16) for i in (1, 3, 5))
        assert max(r, g, b) - min(r, g, b) <= 8, (
            f"{scheme}: --act-notes is {ink}, a hue rather than a neutral"
        )
        assert _contrast(ink, card) > _contrast(dim, card), (
            f"{scheme}: --act-notes {ink} is no stronger than --text-dim {dim} on the card"
        )


def test_the_web_app_holds_the_same_note_limit_as_the_server():
    """The field stops at the limit so nobody types past it and loses the tail
    to a refusal. The number is mirrored rather than fetched, so this is what
    keeps the two from drifting apart.
    """
    js = web.read_asset("app.js").decode()
    assert f"const MAX_NOTES_LENGTH = {MAX_NOTES_LENGTH};" in js, (
        "app.js no longer carries the server's note limit, or carries another"
    )
    handler = re.search(r"async function editNote\(name, fallback = ''\) \{(.*?)\n\}", js, re.S)
    assert handler, "the shared note sheet is gone"
    assert "maxlength: MAX_NOTES_LENGTH" in handler.group(1), "the note field is not capped"
    assert 'maxlength="${maxlength}"' in js, "askText no longer applies a cap to its field"


def test_the_note_button_posts_to_a_route_the_server_serves():
    """A renamed route would leave the button posting into a 404."""
    js = web.read_asset("app.js").decode()
    handler = re.search(r"async function editNote\(name, fallback = ''\) \{(.*?)\n\}", js, re.S)
    assert handler, "the shared note sheet is gone"
    assert "/notes`" in handler.group(1), "the Note button no longer posts to /notes"
    assert (
        "POST", r"^/tasks/([^/]+)/notes$", "handle_task_set_notes",
    ) in ROUTES


def test_the_actions_sheet_offers_the_note_on_every_task():
    """The task page reaches the same sheet the card does, from the ••• menu.

    Offered outside the open/closed condition, so a closed task can be
    annotated too, and it runs the one handler the card runs, so the two ways
    in cannot drift. The docs row for the sheet has to say so as well.
    """
    js = web.read_asset("app.js").decode()
    sheet = re.search(r"function showActions\(task\) \{(.*?)\n\}", js, re.S)
    assert sheet, "the actions sheet builder is gone"
    body = sheet.group(1)
    assert "options.push({ value: 'notes', label: 'Note…' });" in body, "Note… is not on the sheet"
    assert body.index("value: 'notes'") > body.index("} else {"), (
        "Note… is offered to only one kind of task"
    )
    assert body.index("value: 'notes'") < body.index("value: task.pinned"), (
        "Note… has drifted down the sheet, away from the entries that act on the task"
    )
    run = re.search(r"async function runAction\(choice, task\) \{(.*?)\n\}", js, re.S)
    assert run, "runAction is gone"
    assert re.search(r"case 'notes':\s*(//[^\n]*\n\s*)*if \(await editNote\(task\.name", run.group(1)), (
        "the sheet's Note… does not run the card's handler"
    )
    ref = (Path(web.__file__).parent.parent.parent.parent / "docs" / "reference.md").read_text()
    row = next(line for line in ref.splitlines() if line.startswith("| Actions |"))
    assert "`notes`" in row, "the docs do not list notes under the sheet"


# ── the app icon ────────────────────────────────────────────────────────

def test_the_icon_is_a_flat_drawing_rendered_from_its_source():
    """The icon is the same portrait as before, redrawn in a few flat shapes
    and strokes: the shaded original turned to mush at tab size.

    Flatness is asserted by weight: flat shapes compress to a few kilobytes
    and a shaded picture does not — the old 512px icon weighed 300 KB, this
    one under twenty. The source ships beside the renders so the next change
    edits shapes rather than pixels.
    """
    svg = web.read_asset("icon.svg")
    assert svg is not None, "icon.svg, the source of the PNG icons, is not shipped"
    source = svg.decode()
    assert 'viewBox="0 0 512 512"' in source, (
        "the source is not drawn on the 512 canvas the PNGs are rendered at"
    )
    assert web.content_type("icon.svg") == "image/svg+xml"
    for name, cap in (("icon-512.png", 60_000), ("icon-180.png", 25_000)):
        weight = len(web.read_asset(name))
        assert weight < cap, (
            f"{name} weighs {weight} bytes; flat shapes are a few kilobytes, a shaded picture is not"
        )


def test_the_note_sheet_has_a_clear_button_that_empties_the_field():
    """Starting a note over on a phone is select-all and delete; Clear is that
    in one tap. It decides nothing — the sheet stays open, and Save is still
    what writes, with Save on the emptied field being what removes the note —
    so it is offered whether or not there is a note yet, and it is a ghost
    button rather than a bordered one, so it does not read as a second Cancel.
    It sits before Cancel, apart from the two buttons that close the sheet.
    """
    js = web.read_asset("app.js").decode()
    ask = re.search(r"function askText\(title, \{(.*?)\n\}\n", js, re.S)
    assert ask, "askText is gone"
    body = ask.group(1)
    assert "clearLabel = ''" in body, "askText has no clear option, or it is on by default"
    assert re.search(r"\$\{clearLabel \? `<button class=\"btn btn-ghost\" id=\"mx\">", body), (
        "the Clear button is not a ghost button rendered only when asked for"
    )
    split = re.search(r'<div class="split">(.*?)</div>', body, re.S)
    assert split, "the sheet's button row is gone"
    assert re.findall(r'id="(m[xco])"', split.group(1)) == ["mx", "mc", "mo"], (
        "Clear has moved from before Cancel, or a button is missing"
    )
    assert 'class="btn" id="mc"' in split.group(1), (
        "Cancel is no longer the plain bordered button that Clear is set apart from"
    )
    assert "clearBtn.onclick = () => { input.value = ''; input.focus(); };" in body, (
        "Clear no longer empties the field and hands focus back to it"
    )
    assert "close('')" not in body, "Clear closes the sheet; it should only empty the field"

    handler = re.search(r"async function editNote\(name, fallback = ''\) \{(.*?)\n\}", js, re.S)
    assert handler, "the shared note sheet is gone"
    assert "clearLabel: 'Clear'," in handler.group(1), "the note sheet does not ask for Clear"
    assert "current ? 'Clear'" not in handler.group(1), "Clear is withheld from a task without a note"

    css = web.read_asset("app.css").decode()
    assert re.search(r"\n\.btn-ghost \{[^}]*border-color: transparent", css), (
        "the ghost style has grown a border, so Clear no longer differs from Cancel"
    )

    ref = (Path(web.__file__).parent.parent.parent.parent / "docs" / "reference.md").read_text()
    row = next(line for line in ref.splitlines() if line.startswith("| List |"))
    assert "Clear" in row, "the docs do not mention the sheet's Clear button"


# ── the composer's hint ─────────────────────────────────────────────────

def test_the_reply_box_hint_names_no_task():
    """It read "Reply to <name>", and a long name wrapped the hint onto a
    second line, which grew the box before a word was typed. The name is the
    page title already; the hint only has to say what the box is for, so it is
    the same fixed phrase for every task.
    """
    js = web.read_asset("app.js").decode()
    page = js.split("async function renderDetail")[1].split("\n}\n")[0]
    assert 'placeholder="Reply to this task"' in page, "the reply box has lost its fixed hint"
    assert "Reply to ${" not in js, "a placeholder interpolates the task name again"
    hints = re.findall(r'placeholder="([^"]*)"', page)
    assert all("${" not in hint for hint in hints), f"a hint on the task page carries data: {hints}"


# ── getting to a task's page ────────────────────────────────────────────

def test_a_request_that_cannot_reach_the_server_answers_rather_than_throws():
    """`fetch` rejects when the phone cannot reach the server at all, and that
    rejection used to travel out of api.get, out of renderDetail and out of
    route() — leaving no view written while the address bar already pointed at
    the task. Every caller already handles `ok: false`, so a failure is
    reported that way instead.
    """
    js = web.read_asset("app.js").decode()
    request = re.search(r"async request\(method, path, body\) \{(.*?)\n  \},", js, re.S)
    assert request, "api.request is gone"
    body = request.group(1)
    assert re.search(r"try \{\s*resp = await fetch\(path, opts\);\s*\} catch", body), (
        "the fetch is unguarded again, so a dropped request throws"
    )
    assert "ok: false" in body, "a dropped request does not come back as a failed response"
    assert not re.search(r"^\s*const resp = await fetch", body, re.M), (
        "an unguarded await fetch is back in api.request"
    )


def test_every_navigation_goes_through_one_helper():
    """Assigning a hash that is already in the address bar fires no hashchange,
    so the router never runs and the control that led there does nothing. The
    helper routes directly in that case, which is what makes a second tap the
    retry it looks like — so nothing may assign location.hash around it.
    """
    js = web.read_asset("app.js").decode()
    helper = re.search(r"function goTo\(hash\) \{(.*?)\n\}", js, re.S)
    assert helper, "the navigation helper is gone"
    assert re.search(r"if \(\(location\.hash \|\| '#/'\) === hash\) return route\(\);", helper.group(1)), (
        "goTo no longer routes when the hash already matches, so a repeat tap is a no-op"
    )
    assignments = re.findall(r"location\.hash = ", js)
    assert len(assignments) == 1, (
        f"{len(assignments)} direct hash assignments; navigation must go through goTo"
    )
    assert "location.hash = hash;" in helper.group(1), "the one assignment is not goTo's own"
    # The card's Details button is the one this was reported against.
    assert "btn.onclick = () => goTo(`#/t/${encodeURIComponent(btn.dataset.details)}`);" in js, (
        "the Details button no longer navigates through goTo"
    )


def test_the_task_page_says_it_is_loading_before_its_requests_land():
    """Two requests have to answer before a conversation can be drawn. With
    nothing on screen until they do, a slow server is indistinguishable from a
    button that did nothing — which is what sent people tapping Details twice.
    """
    js = web.read_asset("app.js").decode()
    page = js.split("async function renderDetail")[1].split("\n}\n")[0]
    placeholder = page.index("showView(")
    awaited = page.index("await Promise.all")
    assert placeholder < awaited, "the task page renders nothing until its requests land"
    assert "Loading" in page[placeholder:awaited], "the placeholder does not say it is loading"


# ── maths ───────────────────────────────────────────────────────────────

def test_katex_is_pinned_by_version_and_hash_and_fetched_only_on_demand():
    """KaTeX is the one thing the app does not ship: with its fonts it is over
    a megabyte, so it comes from a CDN. Both files are pinned to one version
    and to a hash, so the CDN cannot hand the page a different script, and
    they are requested only when a view on screen has an equation in it.
    """
    js = web.read_asset("app.js").decode()
    index = web.read_asset("index.html").decode()
    assert "katex" not in index.lower(), "index.html loads KaTeX eagerly; every page would pay for it"
    version = re.search(r"const KATEX_VERSION = '(\d+\.\d+\.\d+)';", js)
    assert version, "KaTeX is not pinned to a version"
    assert "cdn.jsdelivr.net/npm/katex@${KATEX_VERSION}/dist/" in js, "the CDN path is not built from the pinned version"
    for key in ("script", "style"):
        assert re.search(rf"{key}: \{{ file: 'katex\.min\.(?:js|css)', integrity: 'sha384-[A-Za-z0-9+/=]{{64}}' \}}", js), (
            f"the KaTeX {key} has no sha384 integrity hash"
        )
    loader = re.search(r"function ensureKaTeX\(\) \{(.*?)\n\}", js, re.S)
    assert loader, "the loader is gone"
    assert loader.group(1).count("crossOrigin = 'anonymous'") == 2, "integrity needs crossorigin on both tags"
    typeset = re.search(r"function typesetMath\(root\) \{(.*?)\n\}", js, re.S)
    assert typeset, "typesetMath is gone"
    assert "if (!pending.length) return undefined;" in typeset.group(1), "KaTeX is fetched even with no maths on screen"
    assert "throwOnError: false" in typeset.group(1), "one bad equation would take the whole message down"
    assert "typesetMath(app);" in re.search(r"function showView\(.*?\n\}", js, re.S).group(0), (
        "views are no longer typeset after they are written"
    )


def test_maths_is_for_messages_not_notes():
    """A note is a line the user typed, and a `$` there is far more likely to
    be a price than an equation, so the note box renders with maths off while
    a message keeps it on."""
    js = web.read_asset("app.js").decode()
    assert "MD.render(task.notes, { maths: false })" in js, "notes are typeset as maths"
    assert "MD.render(entry.content)}" in js, "messages no longer render with maths on by default"
    md = web.read_asset("markdown.js").decode()
    assert "function render(src, { maths = true } = {})" in md, "maths is not on by default"


def test_an_equation_is_readable_before_and_without_katex():
    """The renderer leaves the TeX source on screen until KaTeX has run, or
    for good when it never does. The source is set like code so it reads as
    notation, and a display equation scrolls sideways rather than wrapping —
    an equation broken across lines is a different equation.
    """
    css = web.read_asset("app.css").decode()
    rule = re.search(r"\n\.math:not\(\.math-done\) \{(.*?)\}", css, re.S)
    assert rule and "monospace" in rule.group(1), "untypeset maths is not set like code"
    disp = re.search(r"\n\.math-display \{(.*?)\}", css, re.S)
    assert disp, "display maths has no rule"
    assert "overflow-x: auto" in disp.group(1), "a long display equation wraps"
    assert "display: block" in disp.group(1), "display maths met mid-paragraph would sit inline"
    md = web.read_asset("markdown.js").decode()
    assert "function mathHtml(tex, display, block = false)" in md
    assert md.count("escapeHtml(tex.trim())") == 1, "the TeX source is not escaped before it is written into the page"


# ── unsent replies ──────────────────────────────────────────────────────

def test_an_unsent_reply_is_kept_per_task_until_it_is_sent():
    """The task page is drawn from scratch on every visit and on refresh,
    Show More and every ••• action, so a draft held only in the box was lost
    to any of them. It is kept per task on the phone, restored whenever that
    page is drawn, and forgotten once sent or cleared.
    """
    js = web.read_asset("app.js").decode()
    assert "const DRAFTS_KEY = 'ilan.drafts';" in js
    detail = js.split("async function renderDetail")[1].split("\n}\n")[0]
    assert "saveDraft(task.name, replyBox.value);" in detail, "typing is no longer kept"
    assert "replyBox.value = loadDraft(task.name);" in detail, "a kept draft is not put back"
    assert detail.index("replyBox.value = loadDraft(task.name);") < detail.index("    syncComposer();\n    if (clearBtn)"), (
        "the draft is restored after the buttons decide whether they are live"
    )
    assert "        replyBox.value = '';\n        saveDraft(task.name, '');\n        renderDetail(name);" in detail, (
        "a sent reply is no longer forgotten"
    )
    assert "        replyBox.value = '';\n        saveDraft(task.name, '');\n        // Through" in detail, (
        "Clear no longer forgets the draft"
    )
    assert "if (TERMINAL_STATUSES.has(task.status)) saveDraft(task.name, '');" in detail, (
        "opening a closed task's page keeps its draft"
    )
    assert "moveDraft(task.name, next);" in js, "a renamed task loses its draft"
    card_done = js.split("async function doneFromCard(name) {")[1].split("\n}\n")[0]
    assert "saveDraft(name, '');" in card_done, "Done on the card keeps a draft for a finished task"
    assert "if (choice === 'done') saveDraft(task.name, '');" in js, "Mark done on the sheet keeps the draft"
    prune = js.split("function pruneDrafts(tasks) {")[1].split("\n}\n")[0]
    assert "TERMINAL_STATUSES.has(t.status)" in prune, "a closed task's draft is kept"
    assert "if (!tasks.length) return;" in prune, "an unloaded list would wipe every draft"
    assert "pruneDrafts(state.tasks);" in js.split("function renderList() {")[1].split("\n}\n")[0], (
        "the list no longer drops drafts of tasks closed elsewhere (the app has no Discard)"
    )
    for fn in ("readDrafts", "saveDraft"):
        body = js.split(f"function {fn}(")[1].split("\n}\n")[0]
        assert "catch" in body, f"{fn} would throw where storage is refused"


def test_the_composer_drops_the_home_indicator_gap_while_typing():
    """With the keyboard up, iOS still reports the bottom safe area, so a
    composer padded for it floats a strip of empty page above the keyboard.
    While the keyboard is open the composer keeps only its own padding; at
    rest it still clears the home indicator.

    Keyed on the keyboard being open, which app.js measures, not on the box
    having the cursor: a hardware keyboard gives the box the cursor without
    covering the indicator, and that proxy is gone.
    """
    css = web.read_asset("app.css").decode()
    rest = re.search(r"\n\.composer \{(.*?)\}", css, re.S)
    assert rest and "env(safe-area-inset-bottom)" in rest.group(1), (
        "at rest the composer no longer clears the home indicator"
    )
    typing = re.search(r"\n\.kb-open \.composer \{(.*?)\}", css, re.S)
    assert typing, "nothing changes the composer's padding while the keyboard is open"
    assert re.search(r"padding-bottom:\s*8px;", typing.group(1)), "the keyboard padding is not the plain 8px"
    assert "safe-area" not in typing.group(1), "the safe area is still padded while the keyboard is up"
    assert ".composer:focus-within" not in css, "the cursor-in-the-box proxy is back"


# ── Liquid Glass ────────────────────────────────────────────────────────

def _rgba(value: str) -> tuple[float, float, float, float]:
    m = re.match(r"rgba\((\d+),\s*(\d+),\s*(\d+),\s*([.\d]+)\)", value)
    assert m, f"not an rgba(): {value}"
    return int(m[1]), int(m[2]), int(m[3]), float(m[4])


def _over(tint: str, backdrop: str) -> str:
    r, g, b, a = _rgba(tint)
    br, bg_, bb = (int(backdrop[i:i + 2], 16) for i in (1, 3, 5))
    mix = [round(a * c + (1 - a) * d) for c, d in ((r, br), (g, bg_), (b, bb))]
    return "#%02x%02x%02x" % tuple(mix)


def _glass_tints(css: str) -> tuple[dict[str, str], dict[str, str]]:
    """The translucent glass colours, light and dark. _scheme_values reads hex
    colours only, and a tint is an rgba() by nature."""
    root = re.search(r":root \{(.*?)\n\}", css, re.S)
    dark = re.search(r"@media \(prefers-color-scheme: dark\) \{(.*?)\n  \}", css, re.S)
    assert root and dark
    read = lambda block: dict(re.findall(r"(--glass-[a-z-]+):\s*(rgba\([^)]*\));", block))  # noqa: E731
    light = read(root.group(1))
    return light, {**light, **read(dark.group(1))}


def _saturate(colour: str, amount: float) -> str:
    """*colour* through CSS saturate(*amount*). Browsers apply the filter's
    matrix to the gamma-encoded channels and clamp the result; this matches
    Chrome's rendering of the panes to within a level per channel."""
    r, g, b = (int(colour[i:i + 2], 16) for i in (1, 3, 5))
    s = amount
    out = (
        (0.213 + 0.787 * s) * r + (0.715 - 0.715 * s) * g + (0.072 - 0.072 * s) * b,
        (0.213 - 0.213 * s) * r + (0.715 + 0.285 * s) * g + (0.072 - 0.072 * s) * b,
        (0.213 - 0.213 * s) * r + (0.715 - 0.715 * s) * g + (0.072 + 0.928 * s) * b,
    )
    return "#%02x%02x%02x" % tuple(round(min(255.0, max(0.0, c))) for c in out)


def _behind_the_panes(css: str, values: dict[str, str]) -> dict[str, str]:
    """Every colour a pane can sit over, as its backdrop filter hands it to the
    glass: the page itself, the heart of each ambient pool, and an even mix of
    each pair where two overlap. Those are the darkest and lightest points of
    the light behind the page, so text that holds over all of them holds
    anywhere a pane scrolls."""
    pools = sorted(k for k in values if re.fullmatch(r"--ambient-[a-z]", k))
    assert len(pools) >= 2, f"no ambient light to check against: {pools}"
    behind = {"--bg": values["--bg"], **{p: values[p] for p in pools}}
    for a, b in itertools.combinations(pools, 2):
        behind[f"{a} + {b}"] = _mix(values[a], values[b], .5)
    amount = re.search(r"--glass-blur:[^;]*saturate\((\d+)%\)", css)
    assert amount, "the glass no longer saturates what it blurs"
    return {k: _saturate(v, int(amount.group(1)) / 100) for k, v in behind.items()}


def _pane_surfaces(css: str, values: dict[str, str], glass: dict[str, str]) -> dict[str, str]:
    """The surface text is read off on a pane: its glass at both ends of the
    top-to-bottom gradient, over everything behind it."""
    return {
        f"{stop} over {name}": _over(glass[stop], colour)
        for stop in ("--glass-pane-top", "--glass-pane")
        for name, colour in _behind_the_panes(css, values).items()
    }


def test_glass_keeps_text_readable_in_both_schemes():
    """Glass is see-through, so its legibility depends on what is behind it.
    The controls float over the page and over cards, so the dimmest text the
    app sets on glass has to clear 4.5:1 composited over either, in both
    schemes, at both tint strengths."""
    css = web.read_asset("app.css").decode()
    light, dark = _scheme_values(css)
    tints_light, tints_dark = _glass_tints(css)
    for scheme, values, tints in (("light", light, tints_light), ("dark", dark, tints_dark)):
        assert {"--glass-tint", "--glass-tint-strong"} <= set(tints), f"{scheme}: tints missing: {tints}"
        for tint_var in ("--glass-tint", "--glass-tint-strong"):
            for behind in ("--bg", "--bg-elevated"):
                surface = _over(tints[tint_var], values[behind])
                for ink in ("--text", "--text-dim"):
                    ratio = _contrast(values[ink], surface)
                    assert ratio >= 4.5, (
                        f"{scheme}: {ink} on {tint_var} over {behind} is {ratio:.2f}:1"
                    )
        # The strong tint is what the header, menus and toasts are made of, and
        # those sit over whatever scrolls by — the blue of a reply bubble
        # included. The regular tint only ever sits over the page's own grey.
        surface = _over(tints["--glass-tint-strong"], values["--accent"])
        for ink in ("--text", "--text-dim"):
            ratio = _contrast(values[ink], surface)
            assert ratio >= 4.5, f"{scheme}: {ink} on the strong tint over the accent is {ratio:.2f}:1"


def test_glass_falls_back_to_solid_surfaces():
    """Reduced transparency is an accessibility setting, and not every browser
    has backdrop-filter. Every glass surface must have an opaque fallback in
    both cases — cards and bubbles included — and the text inside a bubble is
    never a glass layer of its own."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    reduced = re.search(r"@media \(prefers-reduced-transparency: reduce\) \{(.*?)\n\}", layer, re.S)
    assert reduced, "no reduced-transparency fallback"
    unsupported = re.search(r"@supports not \(\(backdrop-filter: blur\(1px\)\).*?\{(.*?)\n\}", layer, re.S)
    assert unsupported, "no fallback for browsers without backdrop-filter"
    def listed(block: str, sel: str) -> bool:
        return re.search(rf"^\s*{re.escape(sel)}\s*[,{{]", block, re.M) is not None
    for surface in (".hdr .btn", ".composer textarea", ".ask-bar", ".sheet", ".toast",
                    ".msg-assistant", ".msg-user", ".card"):
        assert listed(reduced.group(1), surface), f"{surface} stays see-through with reduced transparency"
        assert listed(unsupported.group(1), surface), f"{surface} has no fallback without backdrop-filter"
    assert "background: var(--bg-elevated);" in reduced.group(1)
    # Your bubble keeps its stain in the fallback, over an opaque base.
    for block in (reduced.group(1), unsupported.group(1)):
        mine = re.search(r"\.msg-user \{([^}]*)\}", block)
        assert mine and "var(--bg-elevated)" in mine.group(1), "your bubble's fallback is not opaque"
    # The text inside a bubble is never its own glass layer.
    for content in (".msg-body",):
        assert not re.search(rf"(^|[\s,]){re.escape(content)}\s*[,{{]", layer), f"{content} was made glass"


def test_message_bubbles_are_glass_and_stay_readable():
    """The bubbles are panes of the cards' frosted glass: the assistant's
    clear, yours stained with the accent. Their text, the dimmer quoted lines,
    links, the role and time labels at their reduced opacity, and code in your
    bubbles all hold 4.5:1 over every colour the glass can sit over, in both
    schemes."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    pane = "linear-gradient(180deg, var(--glass-pane-top), var(--glass-pane))"
    assistant = re.search(r"\n\.msg-assistant \{(.*?)\}", layer, re.S)
    user = re.search(r"[^,]\n\.msg-user \{(.*?)\}", layer, re.S)
    assert assistant and pane in assistant.group(1), "the assistant's bubble is not the panes' glass"
    assert user and re.search(
        r"linear-gradient\(var\(--glass-user\), var\(--glass-user\)\),\s*" + re.escape(pane), user.group(1),
    ), "your bubble is not the panes' glass stained with the accent"
    assert "color: var(--text);" in user.group(1), "the stained glass does not carry the page's own ink"
    blurred = re.search(r"\n\.card,\n\.msg-assistant,\n\.msg-user \{([^}]*)\}", layer)
    assert blurred and "backdrop-filter: var(--glass-blur);" in blurred.group(1), "the panes lost their blur"
    for rule in (assistant, user):
        assert "inset 0 1px 0" in rule.group(1) and "inset 0 -1px 0" in rule.group(1), "a bubble lost its rim or shade"

    labels = {
        sel: float(re.search(rf"\n\{sel} \{{[^}}]*?opacity: ([.\d]+);", css).group(1)) for sel in (".msg-role", ".msg-foot")
    }
    code = re.search(
        r"\.msg-user \.md-pre \{ background: color-mix\(in srgb, var\((--[a-z-]+)\) (\d+)%, transparent\); \}", css,
    )
    assert code, "code in your bubble lost its fill"

    light, dark = _scheme_values(css)
    glass_light, glass_dark = _glass_tints(css)
    for scheme, values, glass in (("light", light, glass_light), ("dark", dark, glass_dark)):
        accent, stain = values["--accent"], glass["--glass-user"]
        assert _rgba(stain)[:3] == tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5)), (
            f"{scheme}: your bubble is stained {stain}, not the accent {accent}"
        )
        clear = _pane_surfaces(css, values, glass)
        yours = {k: _over(stain, v) for k, v in clear.items()}
        pairs: dict[str, dict[str, tuple[str, str]]] = {}
        for ink in ("--text", "--text-dim", "--accent"):
            pairs[f"the assistant's {ink}"] = {k: (values[ink], v) for k, v in clear.items()}
        pairs["your text"] = {k: (values["--text"], v) for k, v in yours.items()}
        fill, pct = values[code.group(1)], int(code.group(2)) / 100
        pairs["code in your bubble"] = {k: (values["--text"], _mix(fill, v, pct)) for k, v in yours.items()}
        for sel, opacity in labels.items():
            for whose, surfaces in (("the assistant's", clear), ("your", yours)):
                pairs[f"{sel} in {whose} bubble"] = {
                    k: (_mix(values["--text"], v, opacity), v) for k, v in surfaces.items()
                }
        for what, by_backdrop in pairs.items():
            for behind, (fg, bg) in by_backdrop.items():
                ratio = _contrast(fg, bg)
                assert ratio >= 4.5, f"{scheme}: {what} is {ratio:.2f}:1 on the glass at {behind}"


def test_cards_are_glass_lit_by_their_status_and_stay_readable():
    """Each task card is a pane of frosted glass over the light behind the
    page. It keeps its status rail and edge, glows its status beneath, and lets
    the status seep into the glass only as far as the text's own margin. Every
    ink set on a card, and on the note's box inside it, holds 4.5:1 over every
    colour the glass can sit over, in both schemes."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    card = re.search(r"\n\.card \{(.*?)\n\}", layer, re.S)
    assert card, "the cards are not glass"
    body = card.group(1)
    assert "linear-gradient(180deg, var(--glass-pane-top), var(--glass-pane))" in body, "the card is not the panes' glass"
    blurred = re.search(r"\n\.card,\n\.msg-assistant,\n\.msg-user \{([^}]*)\}", layer)
    assert blurred and "backdrop-filter: var(--glass-blur);" in blurred.group(1), "the card has no blur"
    assert re.search(r"box-shadow:[^;]*var\(--row-status", body, re.S), "the card no longer glows its status"
    assert "border:" not in body and "border-left" not in body, "the glass layer touched the status rail or edge"

    # The wash fades out within the padding the text keeps from the rail, so
    # no line of text is ever read through the status colour.
    wash = re.search(r"linear-gradient\(90deg, color-mix\(in srgb, var\(--row-status[^;]*?transparent (\d+)px\)", body)
    assert wash, "the status no longer seeps into the glass from the rail"
    for sel in (".row", ".row-actions"):
        pad = re.search(rf"\n\{sel} \{{[^}}]*?padding: (?:\d+(?:px)? )?(\d+)px", css)
        assert pad and int(wash.group(1)) <= int(pad.group(1)), (
            f"the status wash runs {wash.group(1)}px into the glass, under the text of {sel}"
        )
    notes = re.search(r"\n\.row-notes \{[^}]*?margin: 0 (\d+)px", css)
    assert notes and int(wash.group(1)) <= int(notes.group(1)), "the status wash runs under the note's box"
    inset = re.search(r"\n\.row-notes \{([^}]*)\}", layer)
    assert inset and "background: var(--glass-inset);" in inset.group(1), "the note's box is not a pane set into the card"

    light, dark = _scheme_values(css)
    glass_light, glass_dark = _glass_tints(css)
    levels_light, levels_dark = _level_inks(css)
    inks = ("--text", "--text-dim", "--engine-claude", "--engine-codex", "--danger",
            "--act-tap", "--act-done", "--act-notes", "--accent")
    for scheme, values, glass, levels in (
        ("light", light, glass_light, levels_light), ("dark", dark, glass_dark, levels_dark),
    ):
        scheme_inks = inks + (("--engine-gemini",) if scheme == "light" else ())
        on_card = {ink: values[ink] for ink in scheme_inks} | {f"the {lvl} reasoning level": c for lvl, c in levels.items()}
        in_box = {ink: values[ink] for ink in ("--text", "--text-dim", "--accent")}
        panes = _pane_surfaces(css, values, glass)
        boxed = {k: _over(glass["--glass-inset"], v) for k, v in panes.items()}
        for what, surfaces, on_it in (("a card", panes, on_card), ("the note's box", boxed, in_box)):
            for ink, colour in on_it.items():
                for behind, surface in surfaces.items():
                    ratio = _contrast(colour, surface)
                    assert ratio >= 4.5, f"{scheme}: {ink} on {what} is {ratio:.2f}:1 on the glass at {behind}"


def test_the_light_behind_the_page_is_every_ambient_pool():
    """The contrast checks above test against the --ambient-* colours, so the
    light behind the page has to be exactly those: each pool drawn once, each
    defined for both schemes, fixed to the screen and behind everything."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    light_rule = re.search(r"\nbody::before \{(.*?)\n\}", layer, re.S)
    assert light_rule, "there is no light behind the page"
    rule = light_rule.group(1)
    assert "position: fixed;" in rule and "z-index: -1;" in rule, "the light is not fixed behind the page"
    drawn = re.findall(r"radial-gradient\([^;]*?var\((--ambient-[a-z])\)", rule)
    root = re.search(r":root \{(.*?)\n\}", css, re.S).group(1)
    darkb = re.search(r"@media \(prefers-color-scheme: dark\) \{(.*?)\n  \}", css, re.S).group(1)
    for scheme, block in (("light", root), ("dark", darkb)):
        defined = re.findall(r"(--ambient-[a-z]):\s*#[0-9a-f]{6};", block)
        assert sorted(drawn) == sorted(defined), f"{scheme}: pools drawn {drawn}, defined {defined}"
    assert len(set(drawn)) == len(drawn), f"a pool is drawn twice: {drawn}"
    assert rule.rstrip().endswith("var(--bg);"), "the pools no longer sit on the page's own colour"


def test_the_reply_box_is_a_soft_rectangle_not_a_capsule():
    """A capsule several lines tall reads as a pill rather than a place to
    write, so the reply box takes the bubbles' rounding; Send stays a capsule."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    box = re.findall(r"\n\.composer textarea \{([^}]*)\}", layer)
    radii = [int(m) for b in box for m in re.findall(r"border-radius:\s*(\d+)px;", b)]
    assert radii and all(12 <= r <= 24 for r in radii), f"reply box radius {radii}"
    capsules = re.search(r"\n\.hdr \.btn,\n\.hdr-row \.field,\n(.*?)\{\s*border-radius: var\(--capsule\);", layer, re.S)
    assert capsules and ".composer textarea" not in capsules.group(1), "the reply box is a capsule again"
    assert ".composer #send" in capsules.group(1), "Send lost its capsule"


# ── the on-screen keyboard ──────────────────────────────────────────────

def test_the_reply_bar_follows_the_visible_region_above_the_keyboard():
    """iOS draws the keyboard over the page instead of shrinking it, then
    scrolls or pans to reveal the focused box. Scrolling cannot reveal a box
    in a bar that is sticky to the bottom of the screen, so on a conversation
    long enough to scroll the box stayed under the keyboard. The bar is now
    lifted by --kb, the part of the page the keyboard covers, which app.js
    measures from the visual viewport; the same height above the bar keeps the
    end of the conversation scrollable clear of it.
    """
    css = web.read_asset("app.css").decode()
    js = web.read_asset("app.js").decode()
    dock = re.search(r"\n\.dock \{(.*?)\}", css, re.S)
    assert dock, "the dock is gone"
    assert "bottom: var(--kb, 0px);" in dock.group(1), "the reply bar is not lifted above the keyboard"
    assert "margin-top: var(--kb, 0px);" in dock.group(1), (
        "no scroll room above the lifted bar: the end of the conversation would hide behind it"
    )
    box = re.search(r"\n\.composer textarea \{(.*?)\}", css, re.S)
    assert box and "var(--vvh" in box.group(1), (
        "the reply box is sized against the whole screen, and can outgrow what is visible above the keyboard"
    )
    frosted = re.search(r"\n\.kb-open \.dock \{(.*?)\}", css, re.S)
    assert frosted and "var(--glass-tint-strong)" in frosted.group(1) and "backdrop-filter" in frosted.group(1), (
        "lifted into the conversation, the bar's clear background lets message text show beside the box"
    )
    boot = js[js.index("registerServiceWorker();\n"):]
    assert boot.startswith("registerServiceWorker();\ntrackKeyboard();"), "the keyboard is not tracked from boot"
    track = re.search(r"function trackKeyboard\(.*?\) \{(.*?)\n\}", js, re.S)
    assert track, "trackKeyboard is gone"
    for listened in ("vv.addEventListener('resize', update);", "vv.addEventListener('scroll', update);"):
        assert listened in track.group(1), f"not listening: {listened}"



def test_a_filled_button_on_a_sheet_keeps_its_fill():
    """The sheet's row style paints every .btn near-white, and it outranks
    .btn-primary. A confirm sheet's filled button (Tap, Done, Save) then kept
    only its white label: white on white, a blank button beside Cancel. Each
    place that repaints sheet buttons must give the filled one its accent back,
    later in the same block so it wins."""
    css = web.read_asset("app.css").decode()
    layer = css[css.index("/* ── Liquid Glass"):]
    reduced = re.search(r"@media \(prefers-reduced-transparency: reduce\) \{(.*?)\n\}", layer, re.S).group(1)
    unsupported = re.search(r"@supports not \(\(backdrop-filter: blur\(1px\)\).*?\{(.*?)\n\}", layer, re.S).group(1)
    main_layer = layer[:layer.index("@media (prefers-reduced-transparency")]
    for where, block in (("the glass layer", main_layer), ("reduced transparency", reduced), ("no backdrop-filter", unsupported)):
        rows = [m.end() for m in re.finditer(r"\.sheet \.btn[ ,][^{]*\{[^}]*background", block)]
        assert rows, f"{where}: no sheet button background found"
        fill = re.search(r"\.sheet \.btn-primary \{[^}]*background: var\(--accent\)", block[rows[-1]:])
        assert fill, f"{where}: a filled button on a sheet is painted over with the row colour"
