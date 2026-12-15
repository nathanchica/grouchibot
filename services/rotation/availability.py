from collections.abc import Mapping

from data.party.constants import PartyKind
from data.rotation.cache import get_cached_channel_binding
from services.availability.types import AVAILABILITY_FIND_LOOKAHEAD_DAYS
from services.context import GuildContext, UserTarget
from services.party.availability import load_party_availability
from services.party.errors import PartyError, PartyErrorCode
from services.party.types import PartyAvailabilityResult, PartyRef
from services.rotation.errors import RotationError


async def load_rotation_availability(
    *,
    ctx: GuildContext,
    requester: UserTarget,
    channel_id: int,
    raw_when: str | None = None,
    lookahead_days: int = AVAILABILITY_FIND_LOOKAHEAD_DAYS,
    existing_display_names: Mapping[str, str] | None = None,
) -> PartyAvailabilityResult:
    """Projects and ranks active roster availability for the rotation bound to `channel_id`."""
    binding = await get_cached_channel_binding(server_id=ctx.guild_id, channel_id=channel_id)
    if binding is None or not binding.is_rotation:
        raise RotationError.channel_not_bound(channel_id=channel_id, action="availability")

    try:
        return await load_party_availability(
            ctx=ctx,
            requester=requester,
            party=PartyRef.by_id(binding.party_id),
            raw_when=raw_when,
            lookahead_days=lookahead_days,
            existing_display_names=existing_display_names,
            expected_party_kind=PartyKind.ROTATION,
        )
    except PartyError as err:
        if err.code == PartyErrorCode.PARTY_NOT_FOUND:
            raise RotationError.channel_not_bound(channel_id=channel_id, action="availability") from err
        raise
