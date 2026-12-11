from typing import Final

from utils.documentation import CommandDoc

PARTY_COMMAND_DOCS: Final[CommandDoc] = CommandDoc(
    name="party",
    aliases=("p",),
    summary="Create, join, and manage server parties.",
    children=(
        CommandDoc(
            name="create",
            summary="Open a modal to create a new party.",
        ),
        CommandDoc(
            name="list",
            summary="List all parties in this server sorted alphabetically by alias.",
        ),
        CommandDoc(
            name="<alias>",
            summary="View a party's leaders, details, members button, and quick-action buttons.",
        ),
        CommandDoc(
            name="<alias> availability",
            args="[when]",
            aliases=("avail",),
            summary=(
                "Find party members available now or at a specific time (e.g. `in 2hrs`, `tomorrow 6pm`, `dec 12 3pm`)."
            ),
        ),
        CommandDoc(
            name="join",
            args="<alias>",
            summary="Join a public party (or private party as leader/admin); also works as `party <alias> join`.",
        ),
        CommandDoc(
            name="leave",
            args="<alias>",
            summary="Leave a party; also works as `party <alias> leave`.",
        ),
        CommandDoc(
            name="<alias> self",
            summary="View your membership details, edit your bio, or upgrade to permanent.",
        ),
        CommandDoc(
            name="<alias> add",
            args="[@user...]",
            summary=(
                "(Leader/Admin) Open a form to add permanent or temporary members, "
                "or pass `@user...` to add permanent members directly."
            ),
        ),
        CommandDoc(
            name="<alias> remove",
            args="@user",
            aliases=("kick",),
            summary="(Leader/Admin) Remove a mentioned member from the party.",
        ),
        CommandDoc(
            name="move",
            args="@user <from_alias> <to_alias>",
            aliases=("mv",),
            summary="(Leader/Admin) Move a member from one party to another as a permanent member.",
        ),
        CommandDoc(
            name="<alias> edit",
            summary="(Leader/Admin) Open controls to edit the party's settings or delete the party.",
        ),
        CommandDoc(
            name="<alias> promote",
            args="@user...",
            summary="(Leader/Admin) Promote one or more mentioned server members to party leader.",
        ),
        CommandDoc(
            name="<alias> demote",
            args="@user...",
            summary="(Leader/Admin) Remove party leader status from one or more mentioned users.",
        ),
        CommandDoc(
            name="<alias> delete",
            summary="(Leader/Admin) Delete the party (with confirmation).",
        ),
        CommandDoc(
            name="help",
            summary="Show this party command usage guide.",
        ),
    ),
)
