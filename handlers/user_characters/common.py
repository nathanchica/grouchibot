import logging
from typing import Final

import discord
from discord.ext import commands

from data.metrics.constants import MetricOutcome
from handlers.common import set_command_metric_outcome
from services.classicrank.errors import ClassicRankError, ClassicRankErrorCode

logger = logging.getLogger(__name__)

_CLASSICRANK_REJECTED_ERROR_CODES: Final[frozenset[ClassicRankErrorCode]] = frozenset(
    {
        ClassicRankErrorCode.INVALID_NAME,
        ClassicRankErrorCode.NOT_FOUND,
    }
)


def record_classicrank_error_outcome(
    *,
    target: commands.Context | discord.Interaction,
    error: ClassicRankError,
    character_name: str | None,
    guild_id: int | None,
) -> MetricOutcome:
    """Records the metric outcome and logs non-auth upstream failures for a `ClassicRankError`."""
    outcome = MetricOutcome.REJECTED if error.code in _CLASSICRANK_REJECTED_ERROR_CODES else MetricOutcome.ERROR
    if outcome is MetricOutcome.ERROR and error.code is not ClassicRankErrorCode.AUTH_FAILED:
        logger.warning(
            "ClassicRank lookup failed (%s) for %r in server %s",
            error.code.value,
            character_name,
            guild_id,
        )
    set_command_metric_outcome(target=target, outcome=outcome)
    return outcome
