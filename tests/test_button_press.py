"""#68: one command per press, and a request that never comes back is given up on.

The page is checked the way the rest of its script is: as text, because it runs in a browser and the suite
has no JavaScript runtime here. What matters is which controls guard their commands and which requests are
allowed to hang forever, so the tests read out real call sites rather than counting characters.
"""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "tvpult"
PAGE = (SRC / "static" / "index.html").read_text(encoding="utf-8")


def _function(name: str) -> str:
    """The body of a top-level `function name(...) {…}` in the page, braces balanced."""
    head = re.search(rf"^(?:async )?function {name}\(.*\{{\s*$", PAGE, re.M)
    assert head, f"{name}() was not found in the page"
    start = head.end() - 1  # the "{" that opens the body
    depth = 0
    for i in range(start, len(PAGE)):
        if PAGE[i] == "{":
            depth += 1
        elif PAGE[i] == "}":
            depth -= 1
            if depth == 0:
                return PAGE[start + 1 : i]
    raise AssertionError(f"the body of {name}() is not balanced")


def _calls(name: str) -> list[str]:
    """Every `name(…)` written in the page, parentheses balanced."""
    out = []
    for m in re.finditer(rf"\b{name}\(", PAGE):
        depth, i = 0, m.end() - 1
        while True:
            if PAGE[i] == "(":
                depth += 1
            elif PAGE[i] == ")":
                depth -= 1
                if depth == 0:
                    break
            i += 1
        out.append(PAGE[m.start() : i + 1])
    return out


# --- a request that never comes back -----------------------------------------------------------------
def test_no_request_is_left_to_hang_forever():
    """A computer that fell asleep mid-request: the page has to stop waiting and say so."""
    fetch = _function("fetchJson")
    assert "new AbortController()" in fetch
    assert "signal" in fetch  # ...and the signal actually reaches fetch
    assert re.search(r"setTimeout\(\(\) => \w+\.abort\(\)", fetch)
    assert "clearTimeout" in fetch and "finally" in fetch  # no timer left armed behind it


def test_the_wait_covers_the_answer_as_well_as_the_headers():
    fetch = _function("fetchJson")
    assert "await r.json()" in fetch  # a body that never arrives is the same hang
    assert fetch.index("await r.json()") < fetch.index("finally")


def test_a_given_up_request_speaks_the_pages_language():
    """Not "the user aborted a request": the message is the page's own, in its own language."""
    assert 't("timeout"' in _function("fetchJson")


def test_the_timeout_message_exists_in_both_languages():
    from tvpult.i18n import strings

    for lang in ("en", "ru"):
        text = strings(lang)["page.timeout"]
        assert text.strip() and "{s}" in text


def test_every_request_goes_through_the_timeout():
    """Nothing the page asks for is left to fetch() on its own, where nothing would give up on it."""
    assert PAGE.count("await fetch(") == 1  # the single one, inside fetchJson
    assert not re.search(r"\bawait fetch\(", _function("api"))
    assert not re.search(r"\bawait fetch\(", _function("loadLan"))


def test_the_polls_ask_for_the_short_budget():
    """Polls run every few seconds, so a dead one must free its guard quickly."""
    assert "TIMEOUT.poll" in _function("refreshNow")
    assert "TIMEOUT.poll" in _function("loadLan")
    hello = next(line for line in PAGE.splitlines() if line.startswith("const hello ="))
    assert "TIMEOUT.poll" in hello


def test_a_hung_poll_still_reports_on_the_page():
    """The acceptance criterion: a delayed /api/status shows the usual no-link text, not silence."""
    assert 't("no_link"' in _function("refreshNow")


def test_pairing_is_not_cut_short_by_the_timeout():
    """Pairing waits for a person at the TV — 45 s on the server — so it gets its own, longer limit."""
    for path in ("/api/settings/pair", "/api/setup/pair"):
        pair = next((c for c in _calls("api") if f'"{path}"' in c), None)
        assert pair, f"{path} is no longer called from the page"
        assert "TIMEOUT.pair" in pair, path


# --- one command per press ---------------------------------------------------------------------------
def test_a_second_press_while_a_command_is_on_its_way_is_dropped():
    act = _function("act")
    assert "control" in act
    assert re.search(r"if \(pending\.has\(control\)\)\s*return", act)
    assert "pending.add(control)" in act
    assert "finally" in act and "pending.delete(control)" in act  # and it is given back, even on an error


def test_the_guard_does_not_disable_the_button_it_protects():
    """render() owns `disabled` for these buttons, and a disabled one never gets the pointerup that stops
    a held volume button — so a press is dropped and the control only says it is busy."""
    act = _function("act")
    assert "disabled" not in act
    assert "aria-busy" in act


def test_every_device_command_names_the_control_it_belongs_to():
    commands = [c for c in _calls("act") if "/api/tv/" in c or "/api/bar/" in c]
    assert len(commands) >= 8, f"only {len(commands)} device commands found — did a button lose its act()?"
    for call in commands:
        assert "control" in call, call[:70]


def test_every_key_press_names_a_control():
    presses = [a for a in re.findall(r"\bsendKey\(([^)]*)\)", PAGE)]
    assert presses and all("," in a for a in presses), presses


def test_a_held_button_repeats_only_as_fast_as_the_tv_answers():
    """Repeats while held stay, but each one goes through the same guard as a click."""
    loop = PAGE[PAGE.index('document.querySelectorAll("[data-key]")') : PAGE.index('$("power").onclick')]
    # the click, the first press of a held button, and every repeat while it is held
    assert loop.count("sendKey(b.dataset.key, b)") == 3


def test_repeat_attribute_presence_and_edge_cases():
    """#110: boolean data-repeat has dataset.repeat === '' (falsy); check presence and guard keyboard/pointer edges."""
    loop = PAGE[PAGE.index('document.querySelectorAll("[data-key]")') : PAGE.index('$("power").onclick')]
    assert "if (b.dataset.repeat)" not in loop
    assert "if (!b.dataset.repeat)" not in loop
    assert '"repeat" in b.dataset' in loop
    assert "e.detail === 0" in loop  # keyboard Enter/Space still triggers click
    assert "e.button !== 0" in loop  # ignore non-primary mouse buttons
    assert "b.disabled" in loop  # do not start/continue repeating while disabled
    assert "lostpointercapture" in loop
    assert 'window.addEventListener("blur", stop)' in loop
    pointerdown = loop[loop.index('"pointerdown"') :]
    assert pointerdown.index("stop()") < pointerdown.index("setTimeout")  # prevent leaked interval on re-press
