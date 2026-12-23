"""The README lists what the sensors can read."""

from pathlib import Path

README = (Path(__file__).parent.parent / "README.md").read_text()

# tariff-service 0.12.0 `CurrentRateResponse.period`: the closed set of period names, and
# `none` when no single rate is in force. Current Period reads it verbatim.
PERIODS = (
    "peak",
    "shoulder",
    "off_peak",
    "anytime",
    "controlled_load",
    "solar_soak",
    "saver",
    "solar_sponge",
    "block_1",
    "block_2",
    "none",
)


def _section(heading: str) -> str:
    start = README.index(heading)
    end = README.find("\n#", start + len(heading))
    return README[start : end if end != -1 else None]


def test_readme_lists_every_period_name():
    section = _section("### Period names")
    missing = [p for p in PERIODS if f"`{p}`" not in section]
    assert missing == []


def test_readme_says_saver_and_solar_sponge_are_the_solar_soak_window():
    section = _section("### Period names")
    for name in ("saver", "solar_sponge"):
        line = next(row for row in section.splitlines() if row.startswith(f"| `{name}`"))
        assert "`solar_soak`" in line
