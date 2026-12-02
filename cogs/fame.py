import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Final

import discord
from discord import app_commands
from discord.ext import commands

from db import (
    DEFAULT_EMBED_COLOR,
    DuplicateFameActionError,
    FameError,
    FameSource,
    ServerConfig,
    TimeoutLookupError,
    create_fame_card,
    fetch_active_timeout,
    get_server_config,
    get_user_fame_profile,
    has_mention_command_executed,
    is_database_error,
    modify_user_fame,
    modify_users_fame,
    set_user_fame_as_admin,
)
from utils.avatars import build_group_avatar_file
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR, GUILD_ONLY_ERROR, MAX_FAME_MESSAGE_LENGTH
from utils.documentation import CommandDoc, build_command_usage_embed, get_bot_mention_label
from utils.emoji import emoji_comparison_key, extract_reaction_emoji
from utils.fame_parser import MAX_FAME_TARGETS, FameAction, parse_fame_mention_args
from utils.interactions import send_non_pinging_reply
from utils.lock import KeyedAsyncLock
from utils.perms import is_server_admin
from utils.text import sanitize_user_message
from utils.user import is_bot_or_system_user, is_bot_or_unresolvable, resolve_reaction_author_id
from views.fame import (
    FAME_EMBED_COLOR,
    FameActionView,
    GiveFameButton,
    format_action_headline,
    format_fame_error_message,
)

logger = logging.getLogger(__name__)

REACTION_FAME_MAX_AGE = timedelta(hours=24)

FAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="fame",
    summary="Give +1 fame to one or more mentioned users, with an optional message.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Raise fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars). "
                "Mention yourself alongside others to include yourself in the 24-hour Give fame button."
            ),
        ),
    ),
)

DEFAME_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="defame",
    summary="Drop fame by 1 for one or more mentioned users, with an optional message.",
    children=(
        CommandDoc(
            name="@user... [message]",
            summary=(
                f"Drop fame by 1 for up to {MAX_FAME_TARGETS} mentioned users "
                f"(optional message up to {MAX_FAME_MESSAGE_LENGTH} chars)."
            ),
        ),
    ),
)


@app_commands.guild_only()
class FameCog(commands.GroupCog, group_name="fame", group_description="Fame related commands"):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._mention_locks: KeyedAsyncLock[tuple[str, str]] = KeyedAsyncLock()

    async def cog_load(self) -> None:
        """Registers persistent fame UI components when the cog loads."""
        self.bot.add_dynamic_items(GiveFameButton)

    async def _validate_guild(self, interaction: discord.Interaction) -> bool:
        """Validates that the interaction occurred within a server."""
        if not interaction.guild:
            await interaction.response.send_message(
                GUILD_ONLY_ERROR,
                ephemeral=True,
            )
            return False
        return True

    async def _validate_target(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        allow_self: bool = False,
        action: str = "raise",
    ) -> bool:
        """Validates interaction guild, target member, and self-action permissions."""
        if not await self._validate_guild(interaction):
            return False

        if not allow_self and user.id == interaction.user.id:
            await interaction.response.send_message(
                f"You cannot {action} your own fame!",
                ephemeral=True,
            )
            return False

        if user.bot:
            await interaction.response.send_message(
                f"You cannot {action} fame for a bot!",
                ephemeral=True,
            )
            return False

        return True

    async def _get_embed_color(self, *, guild: discord.Guild | None) -> int:
        """Returns the configured embed hex color for `guild`, or the default color."""
        if guild is None:
            return DEFAULT_EMBED_COLOR.hex_value
        try:
            config = await get_server_config(db=self.bot.db, server_id=str(guild.id))
            return config.embed_color.hex_value
        except Exception:
            logger.warning(
                "Failed to load server config embed color for server %s; using default",
                guild.id,
                exc_info=True,
            )
            return DEFAULT_EMBED_COLOR.hex_value

    async def _create_fame_card_safely(
        self,
        *,
        server_id: str,
        actor_id: str,
        target_ids: list[str],
    ) -> str | None:
        """Persists a raise FameCard, returning None without failing the command on DB errors."""
        try:
            card = await create_fame_card(
                db=self.bot.db,
                server_id=server_id,
                actor_id=actor_id,
                target_ids=target_ids,
                action="raise",
            )
            return card.card_id
        except Exception:
            logger.exception(
                "Failed to create fame card for targets %s in server %s; posting without Give fame button",
                target_ids,
                server_id,
            )
            return None

    async def _authorize_admin(self, *, interaction: discord.Interaction) -> tuple[str | None, int | None]:
        """Loads server config and verifies the user is authorized for admin fame actions.

        Returns `(error_message, embed_color)`. When `error_message` is None, authorization succeeded.
        """
        config = await get_server_config(db=self.bot.db, server_id=str(interaction.guild.id))
        if not is_server_admin(user=interaction.user, admin_role_ids=config.admin_role_ids):
            return ADMIN_PERMISSION_ERROR, None
        return None, config.embed_color.hex_value

    @staticmethod
    def _create_action_embed(
        *,
        actor: discord.User | discord.Member,
        target: discord.Member,
        action_past: str,
        new_total: int,
        embed_color: int = FAME_EMBED_COLOR,
    ) -> discord.Embed:
        """Constructs an embed notification for admin fame updates."""
        headline = format_action_headline(actor=actor, targets=[target], action_past=action_past)
        embed = discord.Embed(
            description=f"{headline}\n\n**{target.display_name}**'s fame level is now `{new_total}`.",
            color=embed_color,
        )
        embed.set_thumbnail(url=target.display_avatar.url)
        return embed

    async def _send_ephemeral_followup_error(self, interaction: discord.Interaction, message: str):
        """Deletes the deferred public thinking placeholder and sends an ephemeral error followup."""
        try:
            await interaction.delete_original_response()
        except discord.NotFound:
            pass
        except discord.HTTPException as err:
            logger.warning(
                "Failed to delete deferred response (status=%s); skipping followup to keep error private",
                err.status,
            )
            return
        await interaction.followup.send(message, ephemeral=True)

    async def _send_action_result(
        self,
        *,
        interaction: discord.Interaction,
        target: discord.Member,
        new_totals: dict[str, int],
        action_past: str,
        action: str | None = None,
        delta: int | None = None,
        message: str | None = None,
        embed_color: int | None = None,
    ):
        """Sends a public followup on success."""
        resolved_color = (
            embed_color if embed_color is not None else await self._get_embed_color(guild=interaction.guild)
        )

        if action is None or delta is None:
            embed = self._create_action_embed(
                actor=interaction.user,
                target=target,
                action_past=action_past,
                new_total=new_totals[str(target.id)],
                embed_color=resolved_color,
            )
            await interaction.followup.send(embed=embed)
            return

        card_id = (
            await self._create_fame_card_safely(
                server_id=str(interaction.guild.id),
                actor_id=str(interaction.user.id),
                target_ids=[str(target.id)],
            )
            if action == "raise"
            else None
        )

        view = FameActionView(
            db=self.bot.db,
            actor=interaction.user,
            targets=[target],
            action=action,
            action_past=action_past,
            delta=delta,
            card_id=card_id,
            message=message,
            embed_color=resolved_color,
        )
        allowed_mentions = discord.AllowedMentions(
            everyone=False,
            roles=False,
            users=[interaction.user, target],
        )
        view.message = await interaction.followup.send(view=view, allowed_mentions=allowed_mentions)

    async def _execute_deferred_fame_action(
        self,
        *,
        interaction: discord.Interaction,
        target: discord.Member,
        action_past: str,
        operation: Callable[[], Awaitable[dict[str, int]]],
        action: str | None = None,
        delta: int | None = None,
        message: str | None = None,
        require_admin: bool = False,
    ):
        """Defers publicly, runs a fame DB operation, and handles errors cleanly."""
        await interaction.response.defer()

        embed_color: int | None = None
        try:
            if require_admin:
                auth_error, embed_color = await self._authorize_admin(interaction=interaction)
                if auth_error is not None:
                    await self._send_ephemeral_followup_error(interaction, auth_error)
                    return
            new_totals = await operation()
        except FameError as err:
            await self._send_ephemeral_followup_error(interaction, format_fame_error_message(error=err))
            return
        except Exception:
            logger.exception("Failed to %s fame for user %s", action_past, target.id)
            await self._send_ephemeral_followup_error(
                interaction,
                GENERIC_ERROR,
            )
            return

        await self._send_action_result(
            interaction=interaction,
            target=target,
            new_totals=new_totals,
            action_past=action_past,
            action=action,
            delta=delta,
            message=message,
            embed_color=embed_color,
        )

    async def _adjust_fame(
        self,
        *,
        interaction: discord.Interaction,
        user: discord.Member,
        delta: int,
        action: str,
        action_past: str,
        source: FameSource,
        message: str | None = None,
    ):
        """Helper to process standard fame adjustments (+1 raise, -1 drop)."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=False, action=action):
            return

        normalized_message, error_message = sanitize_user_message(
            message=message,
            max_length=MAX_FAME_MESSAGE_LENGTH,
        )
        if error_message is not None:
            await interaction.response.send_message(
                error_message,
                ephemeral=True,
            )
            return

        await self._execute_deferred_fame_action(
            interaction=interaction,
            target=user,
            action_past=action_past,
            operation=lambda: modify_user_fame(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                giver_id=str(interaction.user.id),
                receiver_id=str(user.id),
                amount=delta,
                source=source,
            ),
            action=action,
            delta=delta,
            message=normalized_message,
        )

    @app_commands.command(name="raise", description="Raise a user's fame level by 1")
    @app_commands.describe(
        user="The server member to give fame to",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def raise_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ):
        """Increments the target user's fame level by 1."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=1,
            action="raise",
            action_past="raised",
            source=FameSource.FAME_RAISE_COMMAND,
            message=message,
        )

    @app_commands.command(name="drop", description="Decrease a user's fame level by 1")
    @app_commands.describe(
        user="The server member to drop fame for",
        message=f"Optional message to include (max {MAX_FAME_MESSAGE_LENGTH} characters)",
    )
    async def drop_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member,
        *,
        message: app_commands.Range[str, 1, MAX_FAME_MESSAGE_LENGTH] | None = None,
    ):
        """Decrements the target user's fame level by 1."""
        await self._adjust_fame(
            interaction=interaction,
            user=user,
            delta=-1,
            action="drop",
            action_past="dropped",
            source=FameSource.FAME_DROP_COMMAND,
            message=message,
        )

    @app_commands.command(name="set", description="(Admin only) Set a user's fame level to a specified value")
    @app_commands.describe(user="The server member to set fame for", value="The fame level to set")
    async def set_fame(self, interaction: discord.Interaction, *, user: discord.Member, value: int):
        """Overwrites the target user's fame level to a specified value."""
        if not await self._validate_target(interaction=interaction, user=user, allow_self=True, action="set"):
            return

        await self._execute_deferred_fame_action(
            interaction=interaction,
            target=user,
            action_past="set",
            require_admin=True,
            operation=lambda: set_user_fame_as_admin(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                setter_id=str(interaction.user.id),
                target_id=str(user.id),
                new_fame=value,
            ),
        )

    @app_commands.command(name="check", description="Check a user's fame level")
    @app_commands.describe(user="The server member to check (defaults to yourself)")
    async def check_fame(
        self,
        interaction: discord.Interaction,
        user: discord.Member | None = None,
    ):
        """Displays the fame level of a server member."""
        if not await self._validate_guild(interaction):
            return

        target = user or interaction.user
        profile, embed_color = await asyncio.gather(
            get_user_fame_profile(
                db=self.bot.db,
                server_id=str(interaction.guild.id),
                user_id=str(target.id),
            ),
            self._get_embed_color(guild=interaction.guild),
        )

        formatted_fame = str(profile.total_fame)
        embed = discord.Embed(
            title=target.display_name,
            url=f"https://discord.com/users/{target.id}",
            color=embed_color,
        )
        embed.add_field(name="Fame", value=f"`{formatted_fame}`", inline=True)

        embed.set_thumbnail(url=target.display_avatar.url)
        await interaction.response.send_message(embed=embed)

    @app_commands.command(name="board", description="Fame report")
    async def board(self, interaction: discord.Interaction):
        """Placeholder for the fame board command."""
        description = """
### 📈 Top henehoes
> **1.** <@123456789012345678> ` +42 `
> **2.** <@234567890123456789> ` +29 `
> **3.** <@345678901234567890> ` +12 `
> **4.** <@123456789012345678> ` +8 `
> **5.** <@234567890123456789> ` +6 `

### 📉 Top scammers
> **1.** <@456789012345678901> ` -29 `
> **2.** <@567890123456789012> ` -12 `
> **3.** <@678901234567890123> ` -4 `
> **4.** <@456789012345678901> ` -4 `
> **5.** <@567890123456789012> ` -3 `

### 🤝 Top fame sellers
> **1.** <@789012345678901234> gave out **55** fame
> **2.** <@890123456789012345> gave out **40** fame
> **3.** <@901234567890123456> gave out **32** fame
> **4.** <@456789012345678901> gave out **10** fame
> **5.** <@567890123456789012> gave out **5** fame
"""

        embed_color = await self._get_embed_color(guild=interaction.guild)
        embed = discord.Embed(
            title="Aqua Fame Report for Oct 31 - Nov 07",
            description=description,
            color=embed_color,
        )
        embed.set_image(
            url="https://media.discordapp.net/attachments/1560956010074480730/1567828856189223053/image.png?ex=6af0e5a8&is=6aef9428&hm=3acfce7af3b1c8d84c2d590632d2058b65a4d674114e55fef7c94cdea5082502&=&format=webp&quality=lossless&width=512&height=289"
        )

        await interaction.response.send_message(embed=embed)

    async def _reply_mention_usage(
        self,
        *,
        context: commands.Context,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Replies with the usage embed for a fame/defame mention command."""
        embed = build_command_usage_embed(
            doc=doc,
            bot_label=get_bot_mention_label(bot=self.bot, guild=context.guild),
            command_path=command_path,
            color=await self._get_embed_color(guild=context.guild),
        )
        await send_non_pinging_reply(context=context, embed=embed)

    async def _prepare_mention_reply_assets(
        self,
        *,
        guild: discord.Guild,
        action: FameAction,
        actor_id: str,
        all_targets: tuple[discord.Member, ...],
    ) -> tuple[int, str | None, discord.File | None]:
        """Concurrently resolves embed color, optional FameCard ID, and optional group avatar banner."""
        card_target_ids = [str(member.id) for member in all_targets]

        async def _maybe_create_card() -> str | None:
            if action != "raise":
                return None
            return await self._create_fame_card_safely(
                server_id=str(guild.id),
                actor_id=actor_id,
                target_ids=card_target_ids,
            )

        async def _maybe_build_avatars() -> discord.File | None:
            if len(all_targets) < 2:
                return None
            try:
                return await build_group_avatar_file(members=all_targets)
            except Exception:
                logger.warning("Failed to build group avatar banner in server %s", guild.id, exc_info=True)
                return None

        embed_color, card_id, avatar_file = await asyncio.gather(
            self._get_embed_color(guild=guild),
            _maybe_create_card(),
            _maybe_build_avatars(),
        )
        return embed_color, card_id, avatar_file

    async def _handle_fame_mention(
        self,
        *,
        context: commands.Context,
        args: str | None,
        action: FameAction,
        action_past: str,
        delta: int,
        source: FameSource,
        doc: CommandDoc,
        command_path: str,
    ) -> None:
        """Processes `@bot fame` and `@bot defame` mention commands for 1-50 targets."""
        if context.guild is None:
            await send_non_pinging_reply(context=context, message=GUILD_ONLY_ERROR)
            return

        server_id = str(context.guild.id)
        source_message_id = str(context.message.id)

        async with self._mention_locks.acquire((server_id, source_message_id)):
            if await has_mention_command_executed(
                db=self.bot.db,
                server_id=server_id,
                message_id=source_message_id,
            ):
                return

            if args is None or not args.strip():
                await self._reply_mention_usage(context=context, doc=doc, command_path=command_path)
                return

            parsed = await parse_fame_mention_args(context=context, args=args, action=action)
            if not parsed.success:
                await send_non_pinging_reply(context=context, message=parsed.error)
                return

            actor_id = str(context.author.id)
            receiver_ids = [str(member.id) for member in parsed.targets]

            try:
                await modify_users_fame(
                    db=self.bot.db,
                    server_id=server_id,
                    giver_id=actor_id,
                    receiver_ids=receiver_ids,
                    amount=delta,
                    source=source,
                    source_id=source_message_id,
                )
            except DuplicateFameActionError:
                return
            except FameError as err:
                await send_non_pinging_reply(
                    context=context,
                    message=format_fame_error_message(error=err),
                )
                return
            except Exception as err:
                if is_database_error(exc=err):
                    raise
                logger.exception("Failed to %s fame for targets %s via mention command", action, receiver_ids)
                await send_non_pinging_reply(context=context, message=GENERIC_ERROR)
                return

            embed_color, card_id, avatar_file = await self._prepare_mention_reply_assets(
                guild=context.guild,
                action=action,
                actor_id=actor_id,
                all_targets=parsed.all_targets,
            )
            view = FameActionView(
                db=self.bot.db,
                actor=context.author,
                targets=parsed.targets,
                action=action,
                action_past=action_past,
                delta=delta,
                include_actor=parsed.include_actor,
                card_id=card_id,
                avatar_filename=avatar_file.filename if avatar_file is not None else None,
                message=parsed.message,
                embed_color=embed_color,
            )
            view.message = await send_non_pinging_reply(
                context=context,
                view=view,
                file=avatar_file,
            )

    @commands.group(name="fame", invoke_without_command=True, case_insensitive=True)
    async def fame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Gives +1 fame to one or more mentioned users, or shows usage without arguments."""
        await self._handle_fame_mention(
            context=context,
            args=args,
            action="raise",
            action_past="raised",
            delta=1,
            source=FameSource.FAME_MENTION_COMMAND,
            doc=FAME_COMMAND_DOCS,
            command_path="fame",
        )

    @commands.group(name="defame", invoke_without_command=True, case_insensitive=True)
    async def defame_group(self, context: commands.Context, *, args: str | None = None) -> None:
        """Drops fame by 1 for one or more mentioned users, or shows usage without arguments."""
        await self._handle_fame_mention(
            context=context,
            args=args,
            action="drop",
            action_past="dropped",
            delta=-1,
            source=FameSource.DEFAME_MENTION_COMMAND,
            doc=DEFAME_COMMAND_DOCS,
            command_path="defame",
        )

    @staticmethod
    def _get_reaction_fame_delta(*, config: ServerConfig, reaction_emoji: str) -> int | None:
        """Returns +1 or -1 when reaction_emoji matches a configured fame/defame emoji, otherwise None."""
        normalized_reaction = emoji_comparison_key(reaction_emoji)
        if config.fame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.fame_emoji_id):
            return 1
        if config.defame_emoji_id is not None and normalized_reaction == emoji_comparison_key(config.defame_emoji_id):
            return -1
        return None

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        """Silently adjusts a message author's fame when a configured fame/defame reaction is added."""
        # Fast-path guards before DB/API calls: require guild context, recent message (<= 24h), and emoji.
        if payload.guild_id is None:
            return

        if datetime.now(UTC) - discord.utils.snowflake_time(payload.message_id) > REACTION_FAME_MAX_AGE:
            return

        reaction_emoji = extract_reaction_emoji(payload=payload)
        if reaction_emoji is None:
            return

        # Ignore reactions added by the bot itself or placed on the bot's own messages.
        if self.bot.user is not None and (
            payload.user_id == self.bot.user.id or payload.message_author_id == self.bot.user.id
        ):
            return

        # Ignore reactions from bots or Discord system accounts (when member payload is present).
        if payload.member is not None and is_bot_or_system_user(payload.member):
            return

        # Ignore self-reactions when Discord includes message_author_id in the gateway payload.
        if payload.message_author_id is not None and payload.message_author_id == payload.user_id:
            return

        server_id = str(payload.guild_id)
        try:
            config = await get_server_config(db=self.bot.db, server_id=server_id)
        except Exception:
            logger.warning(
                "Failed to load server config for reaction fame in server %s",
                payload.guild_id,
                exc_info=True,
            )
            return

        delta = self._get_reaction_fame_delta(config=config, reaction_emoji=reaction_emoji)
        if delta is None:
            return

        try:
            active_timeout = await fetch_active_timeout(
                db=self.bot.db,
                guild_id=server_id,
                user_id=str(payload.user_id),
            )
        except TimeoutLookupError:
            return
        if active_timeout is not None:
            return

        guild = self.bot.get_guild(payload.guild_id)
        if payload.member is None and await is_bot_or_unresolvable(
            bot=self.bot,
            guild=guild,
            user_id=payload.user_id,
        ):
            return

        receiver_id = await resolve_reaction_author_id(
            bot=self.bot,
            payload=payload,
            guild=guild,
        )
        if receiver_id is None:
            return

        source = FameSource.FAME_REACTION if delta > 0 else FameSource.DEFAME_REACTION
        try:
            await modify_user_fame(
                db=self.bot.db,
                server_id=server_id,
                giver_id=str(payload.user_id),
                receiver_id=str(receiver_id),
                amount=delta,
                source=source,
                source_id=str(payload.message_id),
            )
        except FameError:
            return
        except Exception:
            logger.exception(
                "Failed to apply reaction fame (delta=%s) from user %s to %s in server %s",
                delta,
                payload.user_id,
                receiver_id,
                payload.guild_id,
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(FameCog(bot))
