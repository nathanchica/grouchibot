from typing import Final

from utils.documentation import CommandDoc

PROFILE_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="profile",
    summary="Customize or reset my server-specific profile.",
    children=(
        CommandDoc(
            name="set",
            args="<subcommand>",
            summary="Set my server avatar, banner, nickname, or bio.",
            children=(
                CommandDoc(
                    name="avatar",
                    args="<attachment>",
                    summary="Set my server profile picture (PNG, JPEG, GIF, or WEBP, up to 10 MB).",
                ),
                CommandDoc(
                    name="banner",
                    args="<attachment>",
                    summary="Set my server profile banner (PNG, JPEG, GIF, or WEBP, up to 10 MB).",
                ),
                CommandDoc(
                    name="nick",
                    args="<nickname>",
                    summary="Set my server nickname (up to 32 characters).",
                ),
                CommandDoc(
                    name="bio",
                    args="<text>",
                    aliases=("description",),
                    summary="Set my server bio (up to 190 characters).",
                ),
            ),
        ),
        CommandDoc(
            name="reset",
            args="<subcommand>",
            summary="Reset one or all of my server profile fields to default.",
            children=(
                CommandDoc(name="avatar", summary="Reset my server profile picture."),
                CommandDoc(name="banner", summary="Reset my server profile banner."),
                CommandDoc(name="nick", summary="Reset my server nickname."),
                CommandDoc(
                    name="bio",
                    aliases=("description",),
                    summary="Reset my server bio.",
                ),
                CommandDoc(name="all", summary="Reset all server profile fields."),
            ),
        ),
    ),
)

PROFILE_SET_COMMAND_DOCS: Final[CommandDoc] = PROFILE_COMMAND_DOCS.get_child(name="set")
PROFILE_RESET_COMMAND_DOCS: Final[CommandDoc] = PROFILE_COMMAND_DOCS.get_child(name="reset")
