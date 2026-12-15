import logging
from collections.abc import Awaitable, Callable

import discord

from data.party.constants import PartyMembershipType
from data.rotation.models import Rotation
from services.errors import AdminPermissionError
from services.rotation.errors import RotationError, RotationErrorCode
from services.rotation.rotations import delete_server_rotation
from services.rotation.types import DeleteRotationResult, RotationId, RotationRef
from utils.constants import ADMIN_PERMISSION_ERROR, GENERIC_ERROR
from utils.interactions import send_ephemeral_notice
from utils.text import escape_discord_text
from views.common import (
    CALLER_ONLY_CONTROL_ERROR,
    ViewContext,
    ViewContextMixin,
    authorize_caller_interaction,
    defer_and_authorize_caller_interaction,
    edit_view_from_interaction,
    safe_edit_layout_view,
    sanitize_db_error_message,
)
from views.rotation.formatting.common import (
    ROTATION_DELETE_TIMEOUT_SECONDS,
    ROTATION_NO_LONGER_EXISTS_ERROR,
)
from views.rotation.formatting.errors import format_rotation_error_message
from views.rotation.formatting.notices import format_rotation_deleted_message

logger = logging.getLogger(__name__)


class _ConfirmDeleteRotationButton(discord.ui.Button["RotationDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Confirm Delete", style=discord.ButtonStyle.danger)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await defer_and_authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_CONTROL_ERROR,
        ):
            return

        ctx = view.sync_guild_context(interaction=interaction)
        try:
            result = await delete_server_rotation(
                ctx=ctx,
                actor=interaction.user,
                rotation=RotationRef.by_id(view.rotation_id),
            )
        except AdminPermissionError:
            await send_ephemeral_notice(
                interaction=interaction,
                message=ADMIN_PERMISSION_ERROR,
            )
            return
        except RotationError as err:
            if err.code is RotationErrorCode.ROTATION_NOT_FOUND:
                view.disable_all()
                view.stop()
                view.render_status_layout(
                    title="Rotation Unavailable",
                    body=ROTATION_NO_LONGER_EXISTS_ERROR,
                )
                await edit_view_from_interaction(interaction=interaction, view=view)
                if view.on_rotation_missing is not None:
                    await view.on_rotation_missing(interaction)
                return
            await send_ephemeral_notice(
                interaction=interaction,
                message=format_rotation_error_message(error=err),
            )
            return
        except Exception as err:
            logger.exception("Failed to delete rotation %s in server %s", view.rotation_id, ctx.guild_id)
            await send_ephemeral_notice(
                interaction=interaction,
                message=sanitize_db_error_message(err=err, fallback=GENERIC_ERROR),
            )
            return

        view.rotation = result.rotation
        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Rotation Deleted",
            body=format_rotation_deleted_message(rotation=result.rotation, role_warnings=result.role_warnings),
        )
        await edit_view_from_interaction(interaction=interaction, view=view)
        if view.on_confirmed is not None:
            await view.on_confirmed(interaction, result)


class _CancelDeleteRotationButton(discord.ui.Button["RotationDeleteConfirmView"]):
    def __init__(self) -> None:
        super().__init__(label="Cancel", style=discord.ButtonStyle.secondary)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        if view is None:
            return
        if not view.is_ephemeral and view.message is None and interaction.message is not None:
            view.message = interaction.message

        if not await authorize_caller_interaction(
            interaction=interaction,
            author_id=view.author_id,
            caller_error=CALLER_ONLY_CONTROL_ERROR,
        ):
            return

        escaped_name = escape_discord_text(text=view.rotation.party.name, escape_brackets=True)
        view.disable_all()
        view.stop()
        view.render_status_layout(
            title="Deletion Cancelled",
            body=f"Rotation **{escaped_name}** (`{view.rotation.party.alias}`) was not deleted.",
        )
        await edit_view_from_interaction(interaction=interaction, view=view)


class RotationDeleteConfirmView(ViewContextMixin, discord.ui.LayoutView):
    """Caller-only confirmation card with Confirm Delete and Cancel controls for `/rotation delete`."""

    def __init__(
        self,
        *,
        view_ctx: ViewContext,
        rotation: Rotation,
        is_ephemeral: bool = True,
        interaction: discord.Interaction | None = None,
        on_confirmed: Callable[[discord.Interaction, DeleteRotationResult], Awaitable[None]] | None = None,
        on_rotation_missing: Callable[[discord.Interaction], Awaitable[None]] | None = None,
        timeout: float = ROTATION_DELETE_TIMEOUT_SECONDS,
    ) -> None:
        if rotation.id is None:
            raise ValueError("rotation.id is required for RotationDeleteConfirmView")
        super().__init__(timeout=timeout)
        self.view_ctx = view_ctx
        self.rotation = rotation
        self.rotation_id: RotationId = rotation.id
        self.is_ephemeral = is_ephemeral
        self.interaction: discord.Interaction | None = interaction
        self.on_confirmed = on_confirmed
        self.on_rotation_missing = on_rotation_missing
        self.message: discord.Message | None = None

        self.confirm_button = _ConfirmDeleteRotationButton()
        self.cancel_button = _CancelDeleteRotationButton()
        self.container: discord.ui.Container
        self.render_prompt_layout()

    def render_prompt_layout(self) -> None:
        """Builds and mounts the confirmation prompt listing bound channel, teams, and roster size."""
        escaped_name = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        team_count = len(self.rotation.teams)
        team_noun = "team" if team_count == 1 else "teams"
        member_count = sum(
            1 for member in self.rotation.party.members if member.membership_type == PartyMembershipType.PERMANENT
        )
        member_noun = "member" if member_count == 1 else "members"
        channel_part = (
            f"<#{self.rotation.party.channel_id}>"
            if self.rotation.party.channel_id is not None
            else "its bound channel"
        )
        prompt = (
            f"## Delete Rotation `{self.rotation.party.alias}`?\n"
            f"Are you sure you want to permanently delete **{escaped_name}** "
            f"(`{self.rotation.party.alias}`, bound to {channel_part}, "
            f"{team_count} {team_noun}, {member_count} roster {member_noun})?\n"
            "This will permanently delete all teams, slots, and shifts for this rotation and cannot be undone."
        )
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(prompt),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def render_status_layout(self, *, title: str, body: str) -> None:
        """Replaces the prompt body with a terminal status notice and disabled controls."""
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}\n{body}"),
            discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small),
            discord.ui.ActionRow(self.confirm_button, self.cancel_button),
            accent_color=self.embed_color,
        )
        self.clear_items()
        self.add_item(self.container)

    def disable_all(self) -> None:
        """Disables both confirmation buttons."""
        self.confirm_button.disabled = True
        self.cancel_button.disabled = True

    async def on_timeout(self) -> None:
        """Disables controls and marks the delete prompt as timed out."""
        self.disable_all()
        escaped_name = escape_discord_text(text=self.rotation.party.name, escape_brackets=True)
        self.render_status_layout(
            title="Deletion Timed Out",
            body=(
                f"Delete confirmation timed out. Rotation **{escaped_name}** "
                f"(`{self.rotation.party.alias}`) was not deleted."
            ),
        )
        await safe_edit_layout_view(
            view=self,
            is_ephemeral=self.is_ephemeral,
            message=self.message,
            interaction=self.interaction,
            context_label="rotation delete confirmation",
        )
