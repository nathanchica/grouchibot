"""Post-commit side-effect descriptors and dispatcher for rotation v2 service operations."""

import inspect
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import assert_never
from uuid import UUID

from data.client import DbLifecycleState
from data.common.validators import ensure_utc_datetime, validate_positive_snowflake
from data.rotation_v2.constants import RotationStatus, RotationWakeKind
from data.rotation_v2.protocols import (
    RotationChannelCacheProtocol,
    RotationUnitOfWork,
    RotationUnitOfWorkFactory,
)
from data.rotation_v2.types import CachedRotationChannelBinding
from services.rotation_v2.sticky import StickyBoardStoreProtocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PutChannelBindingEffect:
    """Post-commit effect storing or replacing one cached rotation channel binding."""

    binding: CachedRotationChannelBinding

    def __post_init__(self) -> None:
        """Validates Discord snowflake IDs on the target binding."""
        validate_positive_snowflake(value=self.binding.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.binding.channel_id, field_name="channel_id")

    @property
    def server_id(self) -> int:
        """Returns the server ID owning `binding`."""
        return self.binding.server_id


@dataclass(frozen=True, slots=True)
class SetChannelBindingStatusEffect:
    """Post-commit effect updating a cached rotation's running or stopped status."""

    server_id: int
    rotation_id: UUID
    status: RotationStatus

    def __post_init__(self) -> None:
        """Validates the owning server snowflake ID."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")


@dataclass(frozen=True, slots=True)
class DeleteChannelBindingEffect:
    """Post-commit effect removing cached channel bindings matching `rotation_id` or `channel_id`."""

    server_id: int
    rotation_id: UUID | None = None
    channel_id: int | None = None

    def __post_init__(self) -> None:
        """Validates snowflake IDs and requires at least one target selector."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        if self.channel_id is not None:
            validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        if self.rotation_id is None and self.channel_id is None:
            raise ValueError("DeleteChannelBindingEffect requires rotation_id or channel_id")


@dataclass(frozen=True, slots=True)
class InvalidateServerChannelBindingsEffect:
    """Post-commit effect dropping all cached channel bindings for one server."""

    server_id: int

    def __post_init__(self) -> None:
        """Validates the owning server snowflake ID."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")


type ChannelBindingEffect = (
    PutChannelBindingEffect
    | SetChannelBindingStatusEffect
    | DeleteChannelBindingEffect
    | InvalidateServerChannelBindingsEffect
)


@dataclass(frozen=True, slots=True)
class StickyBoardEffect:
    """Post-commit signal to refresh or remove a rotation channel's sticky claim board."""

    server_id: int
    channel_id: int
    rotation_id: UUID
    remove: bool = False
    sticky_message_id: int | None = None

    def __post_init__(self) -> None:
        """Validates Discord snowflake IDs on the sticky board effect."""
        validate_positive_snowflake(value=self.server_id, field_name="server_id")
        validate_positive_snowflake(value=self.channel_id, field_name="channel_id")
        if self.sticky_message_id is not None:
            validate_positive_snowflake(value=self.sticky_message_id, field_name="sticky_message_id")


@dataclass(frozen=True, slots=True)
class SchedulerWakeEffect:
    """Post-commit nudge advising the background scheduler of an earlier wake timestamp."""

    wake_kind: RotationWakeKind
    wake_at_utc: datetime
    rotation_id: UUID | None = None

    def __post_init__(self) -> None:
        """Normalizes `wake_at_utc` to timezone-aware UTC."""
        object.__setattr__(self, "wake_at_utc", ensure_utc_datetime(self.wake_at_utc))


type NonChannelPostCommitEffect = StickyBoardEffect | SchedulerWakeEffect
type RotationPostCommitEffect = ChannelBindingEffect | NonChannelPostCommitEffect
type StickyBoardEffectHandler = Callable[[StickyBoardEffect], Awaitable[object]]
type SchedulerWakeEffectHandler = Callable[[SchedulerWakeEffect], Awaitable[object] | object]


@dataclass(frozen=True, slots=True)
class EffectDispatchFailure:
    """Records a single post-commit effect failure without blocking sibling effects."""

    effect: RotationPostCommitEffect
    error: Exception


@dataclass(frozen=True, slots=True)
class EffectDispatchResult:
    """Summary of dispatched, skipped, and failed post-commit effects."""

    dispatched_channel_effects: int = 0
    dispatched_sticky_effects: int = 0
    dispatched_wake_effects: int = 0
    skipped_effects: int = 0
    failures: tuple[EffectDispatchFailure, ...] = ()

    @property
    def ok(self) -> bool:
        """Returns True when every attempted effect succeeded."""
        return not self.failures


def _evict_stale_sticky_for_binding(
    *,
    binding: CachedRotationChannelBinding,
    sticky_store: StickyBoardStoreProtocol,
    lifecycle_state: DbLifecycleState | None,
) -> None:
    """Drops sticky state that no longer matches a committed running binding on its channel."""
    if binding.is_running:
        existing_for_rotation = sticky_store.peek_by_rotation(rotation_id=binding.rotation_id)
        if existing_for_rotation is not None and existing_for_rotation.channel_id != binding.channel_id:
            sticky_store.delete(rotation_id=binding.rotation_id, lifecycle_state=lifecycle_state)
        existing_for_channel = sticky_store.peek(channel_id=binding.channel_id)
        if existing_for_channel is not None and existing_for_channel.rotation_id != binding.rotation_id:
            sticky_store.delete(channel_id=binding.channel_id, lifecycle_state=lifecycle_state)
        return

    # Stopped rotations never keep an active sticky claim board.
    sticky_store.delete(
        channel_id=binding.channel_id,
        rotation_id=binding.rotation_id,
        lifecycle_state=lifecycle_state,
    )


def sort_wake_effects(effects: Sequence[SchedulerWakeEffect]) -> tuple[SchedulerWakeEffect, ...]:
    """Deduplicates and deterministically orders scheduler wake effects."""
    unique = tuple(dict.fromkeys(effects))
    return tuple(
        sorted(
            unique,
            key=lambda item: (
                item.wake_at_utc,
                item.wake_kind.value,
                str(item.rotation_id or ""),
            ),
        )
    )


def merge_post_commit_effects(
    *effect_groups: Sequence[NonChannelPostCommitEffect],
) -> tuple[NonChannelPostCommitEffect, ...]:
    """Deduplicates and deterministically orders sticky and scheduler wake effects."""
    wake_effects: list[SchedulerWakeEffect] = []
    sticky_effects: list[StickyBoardEffect] = []
    seen_sticky: set[StickyBoardEffect] = set()

    for group in effect_groups:
        for effect in group:
            if isinstance(effect, SchedulerWakeEffect):
                wake_effects.append(effect)
            elif effect not in seen_sticky:
                seen_sticky.add(effect)
                sticky_effects.append(effect)

    return (*sort_wake_effects(wake_effects), *sticky_effects)


def apply_channel_binding_effect(
    *,
    effect: ChannelBindingEffect,
    channel_cache: RotationChannelCacheProtocol,
    sticky_store: StickyBoardStoreProtocol | None = None,
    lifecycle_state: DbLifecycleState | None = None,
) -> bool:
    """Applies one channel-binding effect synchronously and reconciles sticky state when provided."""
    match effect:
        case PutChannelBindingEffect(binding=binding):
            if sticky_store is not None:
                _evict_stale_sticky_for_binding(
                    binding=binding,
                    sticky_store=sticky_store,
                    lifecycle_state=lifecycle_state,
                )
            return channel_cache.put_binding(binding, lifecycle_state=lifecycle_state)
        case SetChannelBindingStatusEffect(server_id=server_id, rotation_id=rotation_id, status=status):
            if status is RotationStatus.STOPPED and sticky_store is not None:
                sticky_store.delete(rotation_id=rotation_id, lifecycle_state=lifecycle_state)
            return channel_cache.set_status(
                server_id=server_id,
                rotation_id=rotation_id,
                status=status,
                lifecycle_state=lifecycle_state,
            )
        case DeleteChannelBindingEffect(server_id=server_id, rotation_id=rotation_id, channel_id=channel_id):
            if sticky_store is not None:
                # Delete by rotation_id alone when provided so OR-selector matching cannot
                # remove a different rotation's sticky board on channel_id under drift.
                if rotation_id is not None:
                    sticky_store.delete(rotation_id=rotation_id, lifecycle_state=lifecycle_state)
                else:
                    sticky_store.delete(channel_id=channel_id, lifecycle_state=lifecycle_state)
            return channel_cache.delete_binding(
                server_id=server_id,
                rotation_id=rotation_id,
                channel_id=channel_id,
                lifecycle_state=lifecycle_state,
            )
        case InvalidateServerChannelBindingsEffect(server_id=server_id):
            if sticky_store is not None:
                sticky_store.delete(server_id=server_id, lifecycle_state=lifecycle_state)
            return channel_cache.invalidate_server(server_id=server_id, lifecycle_state=lifecycle_state)
        case _ as unreachable:
            assert_never(unreachable)


class RotationEffectDispatcher:
    """Coordinates synchronous channel-cache updates and async post-commit side effects."""

    def __init__(
        self,
        *,
        channel_cache: RotationChannelCacheProtocol,
        sticky_store: StickyBoardStoreProtocol | None = None,
        sticky_handler: StickyBoardEffectHandler | None = None,
        wake_handler: SchedulerWakeEffectHandler | None = None,
    ) -> None:
        self._channel_cache = channel_cache
        self._sticky_store = sticky_store
        self._sticky_handler = sticky_handler
        self._wake_handler = wake_handler

    def _clear_sticky_server_safely(self, *, server_id: int, lifecycle_state: DbLifecycleState | None) -> None:
        if self._sticky_store is None:
            return
        try:
            self._sticky_store.delete(server_id=server_id, lifecycle_state=lifecycle_state)
        except Exception:
            logger.warning(
                "Failed to clear rotation v2 sticky board state for server %s",
                server_id,
                exc_info=True,
            )

    def _invalidate_server_safely(self, *, server_id: int, lifecycle_state: DbLifecycleState | None) -> None:
        try:
            self._channel_cache.invalidate_server(server_id=server_id, lifecycle_state=lifecycle_state)
        except Exception:
            logger.warning(
                "Failed to invalidate rotation v2 channel cache for server %s",
                server_id,
                exc_info=True,
            )
        self._clear_sticky_server_safely(server_id=server_id, lifecycle_state=lifecycle_state)

    def _apply_channel_effect_safely(
        self,
        *,
        effect: ChannelBindingEffect,
        lifecycle_state: DbLifecycleState | None,
        expected_server_id: int | None = None,
    ) -> EffectDispatchFailure | None:
        # Guard against a cross-server channel effect escaping a per-server locked mutation.
        if expected_server_id is not None and effect.server_id != expected_server_id:
            error = ValueError(f"Channel effect targets server '{effect.server_id}', expected '{expected_server_id}'")
            logger.error(
                "Cross-server rotation v2 channel effect detected (expected %s, got %s); invalidating both",
                expected_server_id,
                effect.server_id,
            )
            self._invalidate_server_safely(server_id=expected_server_id, lifecycle_state=lifecycle_state)
            self._invalidate_server_safely(server_id=effect.server_id, lifecycle_state=lifecycle_state)
            return EffectDispatchFailure(effect=effect, error=error)

        try:
            apply_channel_binding_effect(
                effect=effect,
                channel_cache=self._channel_cache,
                sticky_store=self._sticky_store,
                lifecycle_state=lifecycle_state,
            )
            return None
        except Exception as err:
            logger.warning(
                "Failed to apply rotation v2 channel effect %r; invalidating server %s",
                effect,
                effect.server_id,
                exc_info=True,
            )
            self._invalidate_server_safely(server_id=effect.server_id, lifecycle_state=lifecycle_state)
            return EffectDispatchFailure(effect=effect, error=err)

    def apply_channel_effects(
        self,
        effects: Sequence[ChannelBindingEffect],
        *,
        lifecycle_state: DbLifecycleState | None = None,
    ) -> EffectDispatchResult:
        """Synchronously applies a sequence of channel-binding effects with per-effect failure isolation."""
        dispatched = 0
        failures: list[EffectDispatchFailure] = []
        for effect in effects:
            failure = self._apply_channel_effect_safely(effect=effect, lifecycle_state=lifecycle_state)
            if failure is not None:
                failures.append(failure)
            else:
                dispatched += 1
        return EffectDispatchResult(
            dispatched_channel_effects=dispatched,
            failures=tuple(failures),
        )

    async def dispatch(
        self,
        effects: Sequence[RotationPostCommitEffect],
        *,
        lifecycle_state: DbLifecycleState | None = None,
        include_channel_effects: bool = True,
    ) -> EffectDispatchResult:
        """Dispatches post-commit effects in order while isolating individual handler failures."""
        dispatched_channel = 0
        dispatched_sticky = 0
        dispatched_wake = 0
        skipped = 0
        failures: list[EffectDispatchFailure] = []

        for effect in effects:
            match effect:
                case (
                    PutChannelBindingEffect()
                    | SetChannelBindingStatusEffect()
                    | DeleteChannelBindingEffect()
                    | InvalidateServerChannelBindingsEffect()
                ):
                    if not include_channel_effects:
                        continue
                    failure = self._apply_channel_effect_safely(effect=effect, lifecycle_state=lifecycle_state)
                    if failure is not None:
                        failures.append(failure)
                    else:
                        dispatched_channel += 1
                case StickyBoardEffect():
                    if self._sticky_handler is None:
                        skipped += 1
                        continue
                    try:
                        await self._sticky_handler(effect)
                        dispatched_sticky += 1
                    except Exception as err:
                        logger.warning(
                            "Failed to dispatch rotation v2 sticky board effect %r",
                            effect,
                            exc_info=True,
                        )
                        failures.append(EffectDispatchFailure(effect=effect, error=err))
                case SchedulerWakeEffect():
                    if self._wake_handler is None:
                        skipped += 1
                        continue
                    try:
                        maybe_awaitable = self._wake_handler(effect)
                        if inspect.isawaitable(maybe_awaitable):
                            await maybe_awaitable
                        dispatched_wake += 1
                    except Exception as err:
                        logger.warning(
                            "Failed to dispatch rotation v2 scheduler wake effect %r",
                            effect,
                            exc_info=True,
                        )
                        failures.append(EffectDispatchFailure(effect=effect, error=err))
                case _ as unreachable:
                    assert_never(unreachable)

        return EffectDispatchResult(
            dispatched_channel_effects=dispatched_channel,
            dispatched_sticky_effects=dispatched_sticky,
            dispatched_wake_effects=dispatched_wake,
            skipped_effects=skipped,
            failures=tuple(failures),
        )

    async def run_channel_mutation[R](
        self,
        *,
        server_id: int,
        operation: Callable[[RotationUnitOfWork], Awaitable[tuple[R, Sequence[RotationPostCommitEffect]]]],
        idempotent: bool = False,
        operation_name: str | None = None,
        uow_factory: RotationUnitOfWorkFactory | None = None,
    ) -> tuple[R, EffectDispatchResult]:
        """Runs a per-server locked mutation, applies cache effects inside lock, then dispatches async effects."""
        validate_positive_snowflake(value=server_id, field_name="server_id")
        did_commit = False
        had_ambiguous_commit = False
        sync_channel_count = 0
        sync_failures: list[EffectDispatchFailure] = []

        def _on_commit(
            outcome: tuple[R, Sequence[RotationPostCommitEffect]],
            lifecycle_state: DbLifecycleState,
        ) -> None:
            nonlocal did_commit, sync_channel_count
            did_commit = True
            _, effects = outcome
            # Lock boundary: apply only synchronous cache/sticky updates while holding `server_id`'s lock.
            for effect in effects:
                match effect:
                    case (
                        PutChannelBindingEffect()
                        | SetChannelBindingStatusEffect()
                        | DeleteChannelBindingEffect()
                        | InvalidateServerChannelBindingsEffect()
                    ):
                        failure = self._apply_channel_effect_safely(
                            effect=effect,
                            lifecycle_state=lifecycle_state,
                            expected_server_id=server_id,
                        )
                        if failure is not None:
                            sync_failures.append(failure)
                        else:
                            sync_channel_count += 1
                    case StickyBoardEffect() | SchedulerWakeEffect():
                        continue
                    case _ as unreachable:
                        assert_never(unreachable)

        def _on_ambiguous_error(lifecycle_state: DbLifecycleState) -> None:
            nonlocal had_ambiguous_commit
            had_ambiguous_commit = True
            self._clear_sticky_server_safely(server_id=server_id, lifecycle_state=lifecycle_state)

        result, effects = await self._channel_cache.run_mutation(
            server_id=server_id,
            operation=operation,
            on_commit=_on_commit,
            idempotent=idempotent,
            operation_name=operation_name,
            on_ambiguous_error=_on_ambiguous_error,
            uow_factory=uow_factory,
        )

        if not did_commit:
            if had_ambiguous_commit:
                if effects:
                    logger.warning(
                        "Skipping %d post-commit rotation v2 effect(s) for server %s after ambiguous retry return",
                        len(effects),
                        server_id,
                    )
                return result, EffectDispatchResult(skipped_effects=len(effects))
            if effects:
                raise RuntimeError(
                    "Uncommitted rotation v2 mutation returned non-empty post-commit effects; "
                    "call 'await uow.commit()' before returning effects"
                )
            return result, EffectDispatchResult()

        # Async sticky and scheduler handlers run strictly after the per-server cache lock is released.
        async_result = await self.dispatch(effects, include_channel_effects=False)
        merged = EffectDispatchResult(
            dispatched_channel_effects=sync_channel_count + async_result.dispatched_channel_effects,
            dispatched_sticky_effects=async_result.dispatched_sticky_effects,
            dispatched_wake_effects=async_result.dispatched_wake_effects,
            skipped_effects=async_result.skipped_effects,
            failures=(*sync_failures, *async_result.failures),
        )
        return result, merged
