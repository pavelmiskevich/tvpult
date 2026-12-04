"""#61: the config keeps one canonical MAC, so Wake-on-LAN takes every form the config takes."""

import pytest

from tvpult.config import ConfigError, TvConfig, add_tv_to_config, load_config, parse_config
from tvpult.wol import magic_packet

TV = '[tv.living]\nname = "Living room"\nhost = "10.0.0.5"\n'

# One address, two records: one-digit octets (macOS prints 'a:b:c:1:2:3') and the full form.
SHORT, FULL, CANON = "a:b:c:1:2:3", "0A:0B:0C:01:02:03", "0a:0b:0c:01:02:03"


def _mac(raw: str) -> str:
    return parse_config(TV + f'mac = "{raw}"\n').tvs["living"].mac


def test_short_and_full_record_of_one_mac_make_the_same_magic_packet():
    short, full = _mac(SHORT), _mac(FULL)
    assert magic_packet(short) == magic_packet(full)  # before the fix: ValueError on the short form
    assert short == full  # one canonical string, not two spellings of it


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("AA:BB:CC:00:00:01", "aa:bb:cc:00:00:01"),  # uppercase
        ("aa-bb-cc-00-00-01", "aa:bb:cc:00:00:01"),  # dashes, as Windows ipconfig prints them
        ("aabbcc000001", "aa:bb:cc:00:00:01"),  # no separators
        ("a:b:c:1:2:3", "0a:0b:0c:01:02:03"),  # one-digit octets, as macOS prints them
        (" AA:BB:CC:00:00:01 ", "aa:bb:cc:00:00:01"),  # spaces around
    ],
)
def test_every_mac_the_config_takes_becomes_the_canonical_colon_form(raw, expected):
    mac = _mac(raw)
    assert mac == expected
    magic_packet(mac)  # Wake-on-LAN takes what the config took


def test_a_mac_the_config_cannot_read_is_still_an_error():
    with pytest.raises(ConfigError) as e:
        _mac("02:00:00:00:55")
    assert e.value.code == "config_bad_mac"


def test_the_written_config_reads_back_with_the_same_mac():
    # a config written from the canonical form reads back unchanged, and a short record reads back as that form
    add_tv_to_config(TvConfig(id="tv1", name="TV", host="10.0.0.5", mac=SHORT, wake_on_lan=True))
    first = load_config().tvs["tv1"].mac
    assert first == CANON
    add_tv_to_config(TvConfig(id="tv2", name="TV 2", host="10.0.0.6", mac=first, wake_on_lan=True))
    cfg = load_config()
    assert cfg.tvs["tv1"].mac == cfg.tvs["tv2"].mac == CANON
