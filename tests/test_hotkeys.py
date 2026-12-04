"""#60: the keyboard hotkeys work only on the TV screen and leave the page's own controls alone."""

import re
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "tvpult"

PAGE = (SRC / "static" / "index.html").read_text(encoding="utf-8")


def _global_keydown() -> str:
    m = re.search(r'document\.addEventListener\("keydown", \(e\) => \{(.*?)\}\);', PAGE, re.S)
    assert m, "the page's global keydown handler was not found"
    return m.group(1)


def test_the_page_keeps_hotkeys_on_the_tv_screen():
    body = _global_keydown()
    assert '$("tv").hidden' in body  # outside the TV screen (settings, the wizard, the PIN) no key goes to the TV
    # the exact selector matters: a button is not in the blanket list, only Enter yields to it (assertion below),
    # so arrows on a clicked or tab-focused button stay remote-control keys.
    assert 'closest("input, textarea, select")' in body  # fields and dropdowns (the language) keep every key
    assert 'e.key === "Enter" && e.target.closest("button")' in body  # Enter presses the focused button itself
