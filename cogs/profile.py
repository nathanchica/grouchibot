from discord.ext import commands

from handlers.profile import (
    handle_profile_reset_fields,
    handle_profile_reset_usage,
    handle_profile_set_bio,
    handle_profile_set_image,
    handle_profile_set_nick,
    handle_profile_set_usage,
    handle_profile_usage,
)


class ProfileCog(commands.Cog):
    """Mention commands for customizing or resetting the bot's per-server profile."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.group(name="profile", invoke_without_command=True, case_insensitive=True)
    async def profile_group(self, context: commands.Context) -> None:
        """Displays available per-server bot profile subcommands."""
        await handle_profile_usage(bot=self.bot, context=context)

    @profile_group.group(name="set", invoke_without_command=True, case_insensitive=True)
    async def set_group(self, context: commands.Context) -> None:
        """Displays available `profile set` subcommands."""
        await handle_profile_set_usage(bot=self.bot, context=context)

    @set_group.command(name="avatar")
    async def set_avatar(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Sets the bot's per-server avatar from an attached image."""
        await handle_profile_set_image(bot=self.bot, context=context, field_name="avatar", extra=extra)

    @set_group.command(name="banner")
    async def set_banner(self, context: commands.Context, *, extra: str | None = None) -> None:
        """Sets the bot's per-server banner from an attached image."""
        await handle_profile_set_image(bot=self.bot, context=context, field_name="banner", extra=extra)

    @set_group.command(name="nick")
    async def set_nick(self, context: commands.Context, *, nickname: str | None = None) -> None:
        """Sets the bot's per-server nickname."""
        await handle_profile_set_nick(bot=self.bot, context=context, nickname=nickname)

    @set_group.command(name="bio", aliases=["description"])
    async def set_bio(self, context: commands.Context, *, bio: str | None = None) -> None:
        """Sets the bot's per-server bio (About Me)."""
        await handle_profile_set_bio(bot=self.bot, context=context, bio=bio)

    @profile_group.group(name="reset", invoke_without_command=True, case_insensitive=True)
    async def reset_group(self, context: commands.Context) -> None:
        """Displays available `profile reset` subcommands."""
        await handle_profile_reset_usage(bot=self.bot, context=context)

    @reset_group.command(name="avatar")
    async def reset_avatar(self, context: commands.Context) -> None:
        """Resets the bot's per-server avatar to its global default."""
        await handle_profile_reset_fields(bot=self.bot, context=context, fields=("avatar",), label="avatar")

    @reset_group.command(name="banner")
    async def reset_banner(self, context: commands.Context) -> None:
        """Resets the bot's per-server banner to its global default."""
        await handle_profile_reset_fields(bot=self.bot, context=context, fields=("banner",), label="banner")

    @reset_group.command(name="nick")
    async def reset_nick(self, context: commands.Context) -> None:
        """Resets the bot's per-server nickname to its global default."""
        await handle_profile_reset_fields(bot=self.bot, context=context, fields=("nick",), label="nickname")

    @reset_group.command(name="bio", aliases=["description"])
    async def reset_bio(self, context: commands.Context) -> None:
        """Resets the bot's per-server bio to its global default."""
        await handle_profile_reset_fields(bot=self.bot, context=context, fields=("bio",), label="bio")

    @reset_group.command(name="all")
    async def reset_all(self, context: commands.Context) -> None:
        """Resets all per-server bot profile fields to their global defaults."""
        await handle_profile_reset_fields(
            bot=self.bot,
            context=context,
            fields=("nick", "avatar", "banner", "bio"),
            label="profile",
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ProfileCog(bot))
