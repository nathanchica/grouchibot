from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import discord


@dataclass(frozen=True, slots=True)
class CommandDoc:
    """Documentation metadata for a bot command or command group."""

    name: str
    summary: str
    args: str | None = None
    aliases: tuple[str, ...] = ()
    children: tuple[CommandDoc, ...] = ()

    def get_child(self, *, name: str) -> CommandDoc:
        """Returns the direct child CommandDoc matching `name`."""
        for child in self.children:
            if child.name == name:
                return child
        raise KeyError(f"Unknown child command '{name}' under '{self.name}'")


def _append_tree_lines(
    *,
    lines: list[str],
    children: Sequence[CommandDoc],
    prefix: str,
) -> None:
    """Recursively appends box-drawn tree lines for `children`."""
    for index, child in enumerate(children):
        is_last = index == len(children) - 1
        connector = "└─" if is_last else "├─"
        lines.append(f"{prefix}{connector} {child.name}")
        if child.children:
            child_prefix = prefix + ("   " if is_last else "│  ")
            _append_tree_lines(lines=lines, children=child.children, prefix=child_prefix)


def format_command_tree(*, doc: CommandDoc, root_label: str | None = None) -> str:
    """Formats a CommandDoc hierarchy inside a monospace code block."""
    lines = [root_label if root_label is not None else doc.name]
    _append_tree_lines(lines=lines, children=doc.children, prefix="")
    body = "\n".join(lines)
    return f"```\n{body}\n```"


def get_bot_mention_label(
    *,
    bot: discord.Client,
    guild: discord.Guild | None = None,
    fallback: str = "@grouchibot",
) -> str:
    """Returns the bot's `@display_name` label for command usage embed headings."""
    # discord.py types Guild.me as non-optional Member, though uncached guilds and test stubs can yield None.
    guild_me: discord.Member | None = getattr(guild, "me", None) if guild is not None else None
    if guild_me is not None:
        return f"@{guild_me.display_name}"
    if bot.user is not None:
        return f"@{bot.user.display_name}"
    return fallback


def _format_name_with_aliases(*, label: str, aliases: Sequence[str]) -> str:
    """Appends bracketed aliases (`[a/b]`) to a command label when aliases are defined."""
    return f"{label} [{'/'.join(aliases)}]" if aliases else label


def build_command_usage_embed(
    *,
    doc: CommandDoc,
    bot_label: str,
    command_path: str | None = None,
    color: int,
) -> discord.Embed:
    """Constructs a tree-formatted usage embed for a command, command group, or top-level help."""
    normalized_path = command_path.strip() if command_path is not None else ""
    title = _format_name_with_aliases(label=normalized_path or doc.name, aliases=doc.aliases)
    embed = discord.Embed(title=title, description=doc.summary, color=color)
    heading = f"{bot_label} {normalized_path}" if normalized_path else bot_label
    root_label = normalized_path or bot_label
    embed.add_field(
        name=heading,
        value=format_command_tree(doc=doc, root_label=root_label),
        inline=False,
    )
    for child in doc.children:
        child_label = _format_name_with_aliases(label=child.name, aliases=child.aliases)
        signature = f"{heading} {child_label}"
        if child.args:
            signature = f"{signature} {child.args}"
        embed.add_field(name=signature, value=child.summary, inline=False)
    return embed
