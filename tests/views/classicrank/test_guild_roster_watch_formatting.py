from datetime import UTC, datetime

import pytest

from services.classicrank.constants import CLASSICRANK_SITE_URL
from services.classicrank.guild_roster_watch_types import DepartedGuildMember
from utils.constants import UNICODE_BULLET, UNICODE_ELLIPSIS, UNICODE_EM_DASH, UNICODE_ZERO_WIDTH_SPACE
from views.classicrank.guild_roster_watch_formatting import (
    GUILD_ROSTER_WATCH_DEPARTURES_INTRO,
    GUILD_ROSTER_WATCH_EMBED_TITLE,
    GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH,
    GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING,
    build_guild_roster_watch_embeds,
    format_departed_member_line,
)

_SOURCE_TIME = datetime(2026, 12, 23, 0, 5, 12, tzinfo=UTC)
_EXPECTED_SOURCE_FOOTER = f"-# Source: [ClassicRank]({CLASSICRANK_SITE_URL}) (2026-12-23 00:05 UTC)"
_EMBED_COLOR = 0x336699


def test_format_departed_member_line_registered_and_unregistered() -> None:
    registered = DepartedGuildMember(
        character_name="Lumi",
        guild_name="ChaneI",
        user_id=123456789012345678,
        user_display_name="nathan",
    )
    assert format_departed_member_line(entry=registered) == (
        f"Lumi (ChaneI) {UNICODE_BULLET} [nathan](https://discord.com/users/123456789012345678)"
    )

    unregistered = DepartedGuildMember(
        character_name="Lumi",
        guild_name="ChaneI",
    )
    line = format_departed_member_line(entry=unregistered)
    assert line == "Lumi (ChaneI)"
    assert UNICODE_BULLET not in line


def test_format_departed_member_line_escapes_markdown_brackets_mentions_and_falls_back() -> None:
    entry = DepartedGuildMember(
        character_name="Lu*mi_~`||@everyone",
        guild_name="Gu`ild\n<@123456789012345678>",
        user_id=987654321098765432,
        user_display_name="[evil](https://x.com) *bold* ||spoil|| @here",
    )
    line = format_departed_member_line(entry=entry)

    # Character and guild names escape markdown and neutralize mentions.
    assert f"Lu\\*mi\\_\\~\\`|{UNICODE_ZERO_WIDTH_SPACE}|@{UNICODE_ZERO_WIDTH_SPACE}everyone" in line
    assert f"Gu\\`ild <@{UNICODE_ZERO_WIDTH_SPACE}123456789012345678>" in line
    assert "\n" not in line
    # Masked link label escapes brackets/markdown so external URLs cannot break out of the profile link.
    assert "\\[evil\\](https://x.com)" in line
    assert "\\*bold\\*" in line
    assert f"|{UNICODE_ZERO_WIDTH_SPACE}|spoil|{UNICODE_ZERO_WIDTH_SPACE}|" in line
    assert f"@{UNICODE_ZERO_WIDTH_SPACE}here" in line
    assert line.endswith("](https://discord.com/users/987654321098765432)")

    blank_name = DepartedGuildMember(
        character_name="Solo",
        guild_name="ChaneI",
        user_id=42,
        user_display_name="   \n\t  ",
    )
    assert (
        format_departed_member_line(entry=blank_name)
        == f"Solo (ChaneI) {UNICODE_BULLET} [User 42](https://discord.com/users/42)"
    )


def test_build_guild_roster_watch_embeds_returns_empty_when_no_updates() -> None:
    embeds = build_guild_roster_watch_embeds(
        departures=(),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
    )
    assert embeds == ()


def test_build_guild_roster_watch_embeds_sorts_and_combines_with_single_missing_guild() -> None:
    departures = (
        DepartedGuildMember(character_name="zeta", guild_name="Bravo"),
        DepartedGuildMember(character_name="Beta", guild_name="alpha"),
        DepartedGuildMember(character_name="alpha", guild_name="Alpha", user_id=101, user_display_name="Alice"),
    )
    embeds = build_guild_roster_watch_embeds(
        departures=departures,
        missing_guild_names=("Lost*Guild", "lost*guild"),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
    )

    assert len(embeds) == 1
    embed = embeds[0]
    assert embed.title == GUILD_ROSTER_WATCH_EMBED_TITLE
    assert embed.color is not None
    assert embed.color.value == _EMBED_COLOR
    assert embed.footer.text is None

    description = embed.description or ""
    assert UNICODE_EM_DASH not in description
    assert description.startswith(GUILD_ROSTER_WATCH_DEPARTURES_INTRO)
    assert description.endswith(f"\n\n{_EXPECTED_SOURCE_FOOTER}")

    pos_alpha = description.index(f"alpha (Alpha) {UNICODE_BULLET} [Alice](https://discord.com/users/101)")
    pos_beta = description.index("Beta (alpha)")
    pos_zeta = description.index("zeta (Bravo)")
    assert pos_alpha < pos_beta < pos_zeta

    assert GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING in description
    assert "Couldn't find this watched guild on ClassicRank" in description
    assert "Remove it with `@grouchibot config guildrosterwatch edit` (or `guildwatch edit`)" in description
    assert "- Lost\\*Guild" in description
    assert description.count("Lost\\*Guild") == 1


def test_build_guild_roster_watch_embeds_standalone_plural_missing_guilds() -> None:
    embeds = build_guild_roster_watch_embeds(
        departures=(),
        missing_guild_names=("Zed", "alpha", "Alpha"),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
    )

    assert len(embeds) == 1
    description = embeds[0].description or ""
    assert UNICODE_EM_DASH not in description
    assert GUILD_ROSTER_WATCH_DEPARTURES_INTRO not in description
    assert GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING in description
    assert "Couldn't find these watched guilds on ClassicRank" in description
    assert "Remove them with `@grouchibot config guildrosterwatch edit` (or `guildwatch edit`)" in description
    assert description.index("- alpha") < description.index("- Zed")
    assert description.endswith(f"\n\n{_EXPECTED_SOURCE_FOOTER}")


def test_build_guild_roster_watch_embeds_paginates_large_departure_list_without_dropping_entries() -> None:
    departures = tuple(
        DepartedGuildMember(
            character_name=f"CharacterName{i:03d}",
            guild_name="LongGuildNameHere",
            user_id=100000000000000000 + i,
            user_display_name=f"DisplayUser{i:03d}",
        )
        for i in range(80)
    )
    embeds = build_guild_roster_watch_embeds(
        departures=departures,
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
    )

    assert len(embeds) >= 2
    combined = "\n".join(embed.description or "" for embed in embeds)
    for page_index, embed in enumerate(embeds, start=1):
        description = embed.description or ""
        assert len(description) <= GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH
        assert description.startswith(GUILD_ROSTER_WATCH_DEPARTURES_INTRO)
        assert description.endswith(f"\n\n{_EXPECTED_SOURCE_FOOTER}")
        assert embed.footer.text == f"Page {page_index}/{len(embeds)}"
        assert embed.color is not None
        assert embed.color.value == _EMBED_COLOR
        assert UNICODE_EM_DASH not in description

    for i in range(80):
        assert f"CharacterName{i:03d} (LongGuildNameHere)" in combined


def test_build_guild_roster_watch_embeds_spills_missing_guilds_to_next_page_when_needed() -> None:
    departures = tuple(DepartedGuildMember(character_name=f"Char{i:02d}", guild_name="Alpha") for i in range(12))
    embeds = build_guild_roster_watch_embeds(
        departures=departures,
        missing_guild_names=("DisbandedOne", "DisbandedTwo"),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=400,
    )

    assert len(embeds) >= 2
    for page_index, embed in enumerate(embeds, start=1):
        description = embed.description or ""
        assert len(description) <= 400
        assert description.endswith(f"\n\n{_EXPECTED_SOURCE_FOOTER}")
        assert embed.footer.text == f"Page {page_index}/{len(embeds)}"

    # The missing-guilds notice spills onto its own page(s) instead of exceeding the budget.
    assert GUILD_ROSTER_WATCH_MISSING_GUILDS_HEADING not in (embeds[0].description or "")
    combined = "\n".join(embed.description or "" for embed in embeds)
    assert "- DisbandedOne" in combined
    assert "- DisbandedTwo" in combined
    for i in range(12):
        assert f"Char{i:02d} (Alpha)" in combined


def test_build_guild_roster_watch_embeds_bounds_oversized_line_and_rejects_invalid_budget() -> None:
    with pytest.raises(ValueError, match="max_description_length"):
        build_guild_roster_watch_embeds(
            departures=(DepartedGuildMember(character_name="A", guild_name="B"),),
            missing_guild_names=(),
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
            max_description_length=0,
        )

    with pytest.raises(ValueError, match="max_description_length"):
        build_guild_roster_watch_embeds(
            departures=(DepartedGuildMember(character_name="A", guild_name="B"),),
            missing_guild_names=(),
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
            max_description_length=GUILD_ROSTER_WATCH_MAX_DESCRIPTION_LENGTH + 1,
        )

    with pytest.raises(ValueError, match="too small"):
        build_guild_roster_watch_embeds(
            departures=(DepartedGuildMember(character_name="A", guild_name="B"),),
            missing_guild_names=(),
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
            max_description_length=20,
        )

    with pytest.raises(ValueError, match="too small"):
        build_guild_roster_watch_embeds(
            departures=(DepartedGuildMember(character_name="A", guild_name="B"),),
            missing_guild_names=(),
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
            max_description_length=len(_EXPECTED_SOURCE_FOOTER) + 10,
        )

    with pytest.raises(ValueError, match="max_description_length"):
        build_guild_roster_watch_embeds(
            departures=(DepartedGuildMember(character_name="A", guild_name="B"),),
            missing_guild_names=(),
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
            max_description_length=True,
        )

    with pytest.raises(ValueError, match="missing_guild_names"):
        build_guild_roster_watch_embeds(
            departures=(),
            missing_guild_names="ChaneI",
            embed_color=_EMBED_COLOR,
            source_timestamp=_SOURCE_TIME,
        )

    # Single line longer than remaining page budget gets truncated cleanly instead of exceeding max length.
    long_entry = DepartedGuildMember(character_name="VeryLongCharacterName" * 8, guild_name="Guild")
    embeds = build_guild_roster_watch_embeds(
        departures=(long_entry,),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=160,
    )
    assert len(embeds) == 1
    description = embeds[0].description or ""
    assert len(description) <= 160
    assert UNICODE_ELLIPSIS in description

    # Registered oversized departure line shrinks the character/guild prefix while keeping the masked link intact.
    long_registered = DepartedGuildMember(
        character_name="VeryLongCharacterName" * 8,
        guild_name="GuildName",
        user_id=123456789012345678,
        user_display_name="nathan",
    )
    reg_embeds = build_guild_roster_watch_embeds(
        departures=(long_registered,),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=220,
    )
    assert len(reg_embeds) == 1
    reg_description = reg_embeds[0].description or ""
    assert len(reg_description) <= 220
    assert f"{UNICODE_BULLET} [nathan](https://discord.com/users/123456789012345678)" in reg_description
    assert UNICODE_ELLIPSIS in reg_description

    # Registered entry whose link suffix alone exceeds the line budget omits the link cleanly.
    short_registered = DepartedGuildMember(
        character_name="Lumi",
        guild_name="ChaneI",
        user_id=123456789012345678,
        user_display_name="nathan",
    )
    omitted_link_embeds = build_guild_roster_watch_embeds(
        departures=(short_registered,),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=147,
    )
    assert len(omitted_link_embeds) == 1
    omitted_description = omitted_link_embeds[0].description or ""
    assert len(omitted_description) <= 147
    assert "Lumi (ChaneI)" in omitted_description
    assert UNICODE_BULLET not in omitted_description
    assert "https://discord.com/users/" not in omitted_description

    # When the link suffix cannot fit and the plain prefix is also too long, bound only the plain prefix.
    long_unfit_registered = DepartedGuildMember(
        character_name="VeryLongCharacterName" * 4,
        guild_name="GuildName",
        user_id=123456789012345678,
        user_display_name="nathan",
    )
    bounded_plain_embeds = build_guild_roster_watch_embeds(
        departures=(long_unfit_registered,),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=147,
    )
    assert len(bounded_plain_embeds) == 1
    bounded_plain_description = bounded_plain_embeds[0].description or ""
    assert len(bounded_plain_description) <= 147
    assert UNICODE_ELLIPSIS in bounded_plain_description
    assert UNICODE_BULLET not in bounded_plain_description
    assert "https://discord.com/users/" not in bounded_plain_description

    # Truncation avoids leaving a dangling odd trailing escape backslash before the ellipsis.
    escaped_entry = DepartedGuildMember(
        character_name="a*b*c*d*e*f*g*h*i*j*k*l*m*n*o*p*q*r*s*t",
        guild_name="Guild",
    )
    esc_embeds = build_guild_roster_watch_embeds(
        departures=(escaped_entry,),
        missing_guild_names=(),
        embed_color=_EMBED_COLOR,
        source_timestamp=_SOURCE_TIME,
        max_description_length=140,
    )
    assert len(esc_embeds) == 1
    esc_description = esc_embeds[0].description or ""
    assert len(esc_description) <= 140
    assert f"\\{UNICODE_ELLIPSIS}" not in esc_description
