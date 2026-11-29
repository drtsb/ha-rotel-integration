"""Data update coordinator for the Rotel integration.

The coordinator polls the amplifier, but it does not rely on the poll: a task
listens to what the device reports on its own, so the entities follow the front
panel (or the Rotel app, or a remote) immediately. Every change the
coordinator sees — pushed or polled — is announced on the event bus, which is
what makes automations possible without waiting for the next poll.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    VOLUME,
    Applied,
    RotelApi,
    RotelApiConnectionError,
    RotelApiError,
    RotelApiProtocolError,
    RotelStatus,
)
from .const import (
    DEFAULT_POLL_INTERVAL,
    DEFAULT_REMEMBER_SOURCE_VOLUME,
    DOMAIN,
    EVENT_COMMAND_RECEIVED,
    MIN_PUSH_POLL_INTERVAL,
    ORIGIN_COMMAND,
    ORIGIN_POLL,
    ORIGIN_PUSH,
)
from .protocol import RotelCommand, RotelInput, RotelModel

LOGGER: logging.Logger = logging.getLogger(__package__)

#: Attributes that are not a state of the amplifier and therefore never
#: reported as a change: the set of unanswered queries moves whenever a
#: firmware answers something new.
_QUIET_ATTRIBUTES: frozenset[str] = frozenset({"unsupported"})

#: Debounce interval for push updates (seconds). Prevents flickering when
#: the device sends multiple rapid reports (e.g., volume knob turns).
PUSH_DEBOUNCE_SECONDS: float = 0.1

#: Storage version of the per-source volume memory. Bump it when the on-disk
#: shape of ``_source_volumes`` changes so old files are not misread.
SOURCE_VOLUMES_STORAGE_VERSION: int = 1


@dataclass(frozen=True, slots=True)
class RotelData:
    """Immutable state of an amplifier, as last seen by the coordinator."""

    power: bool | None = None
    volume_db: float | None = None
    mute: bool | None = None
    source: RotelInput | None = None
    record_source: RotelInput | None = None
    firmware: str | None = None
    device_model: str | None = None
    #: Volume exactly as the device reported it (front panel scale).
    volume_raw: str | None = None
    #: True while the amplifier pins the volume (``volume=fix``).
    is_volume_fixed: bool | None = None
    #: Tone block in dB, and the balance in L01..L15/R01..R15 steps.
    bass_db: int | None = None
    treble_db: int | None = None
    balance: int | None = None
    #: True while the tone block is bypassed.
    tone_bypass: bool | None = None
    #: Speaker groups that are switched on.
    speaker_a: bool | None = None
    speaker_b: bool | None = None
    #: Front display brightness, ``0`` is the brightest.
    dimmer: int | None = None
    #: DAC sample rate the unit reports (``44.1``, ``96``, ``off`` …).
    sample_rate: str | None = None
    unsupported: frozenset[str] = frozenset()

    @classmethod
    def from_status(cls, status: RotelStatus) -> RotelData:
        """Build entity data from a raw API snapshot."""
        return cls(
            power=status.power,
            volume_db=status.volume_db,
            mute=status.mute,
            source=status.source,
            record_source=status.record_source,
            firmware=status.firmware,
            device_model=status.model,
            volume_raw=status.volume_raw,
            is_volume_fixed=status.is_volume_fixed,
            bass_db=status.bass_db,
            treble_db=status.treble_db,
            balance=status.balance,
            tone_bypass=status.tone_bypass,
            speaker_a=status.speaker_a,
            speaker_b=status.speaker_b,
            dimmer=status.dimmer,
            sample_rate=status.sample_rate,
            unsupported=status.unsupported,
        )

    def apply(self, **updates: Any) -> RotelData:
        """Return a copy with the given fields replaced.

        Only the fields that are passed are replaced, and ``None`` never is:
        a caller that optimistically updates one property after a command
        leaves the values still unknown to the device untouched.
        """
        return replace(self, **{k: v for k, v in updates.items() if v is not None})


#: Attributes of the state a device can report. A field is only ever decoded
#: into one of them, so filtering by this set is what keeps an unexpected key
#: from reaching ``RotelData.apply``.
STATE_ATTRIBUTES: frozenset[str] = frozenset(item.name for item in fields(RotelData))


def changed_fields(previous: RotelData, current: RotelData) -> dict[str, tuple[Any, Any]]:
    """Return the attributes that moved, as ``{attribute: (before, after)}``.

    A value that is unknown on either side is not a change: the very first
    snapshot is no reason to announce anything, and a firmware that stops
    answering a query must not look like the amplifier was reset.
    """
    changed: dict[str, tuple[Any, Any]] = {}
    for attribute in STATE_ATTRIBUTES - _QUIET_ATTRIBUTES:
        before = getattr(previous, attribute)
        after = getattr(current, attribute)
        if before is None or after is None or before == after:
            continue
        changed[attribute] = (before, after)
    return changed


def _plain(value: Any) -> Any:
    """Return a value that survives the trip through the event bus."""
    return value.value if isinstance(value, RotelInput) else value


type RotelConfigEntry = ConfigEntry[RotelApi]


class RotelCoordinator(DataUpdateCoordinator[RotelData]):
    """Poll an amplifier, follow its reports, and share both with the platforms."""

    config_entry: RotelConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: RotelConfigEntry,
        api: RotelApi,
        model: RotelModel,
        poll_interval: int = DEFAULT_POLL_INTERVAL,
        *,
        push_updates: bool = True,
        remember_source_volume: bool = DEFAULT_REMEMBER_SOURCE_VOLUME,
    ) -> None:
        """Initialise the coordinator."""
        super().__init__(
            hass,
            LOGGER,
            config_entry=config_entry,
            name=f"{DOMAIN} ({config_entry.title})",
            update_interval=timedelta(
                seconds=self._effective_interval(poll_interval, push_updates)
            ),
            always_update=False,
        )
        self.api = api
        self.model = model
        #: Whether to react to what the device reports without being asked.
        self.push_updates = push_updates
        #: Remember the last volume of each input and restore it on source change.
        self.remember_source_volume = remember_source_volume
        #: Poll interval the user asked for, so the coordinator can restore it.
        self._requested_interval = poll_interval
        #: Consecutive failed polls, surfaced through diagnostics.
        self.consecutive_failures = 0
        #: Reports applied and events fired, for the diagnostics download.
        self.push_reports = 0
        self.push_events = 0
        self._listener: asyncio.Task[None] | None = None
        #: State the event tracker compares against, and where the change that
        #: is being published came from.
        self._reported: RotelData | None = None
        self._origin: str = ORIGIN_POLL
        #: Volume active before entering a fixed-volume input, so it can be
        #: restored when the user leaves it. The amplifier pins the volume to
        #: the fixed level of the input and does not remember the previous one.
        self._volume_before_fixed: float | None = None
        #: Last volume used on each input, keyed by the input name. Restored
        #: when the user returns to the input (while ``remember_source_volume``
        #: is on) and persisted to disk so it survives a restart.
        self._source_volumes: dict[str, float] = {}
        #: Persists ``_source_volumes`` across restarts of Home Assistant.
        self._store: Store[dict[str, float]] = Store(
            hass,
            SOURCE_VOLUMES_STORAGE_VERSION,
            f"{DOMAIN}.source_volumes.{config_entry.entry_id}",
        )
        self._device_id: str | None = None
        #: Debouncing for push updates: accumulate rapid reports and apply once.
        self._pending_push: dict[str, Any] | None = None
        self._debounce_handle: asyncio.TimerHandle | None = None

    @staticmethod
    def _effective_interval(poll_interval: int, push_updates: bool) -> int:
        """Poll interval, slowed down when push updates carry the state.

        A device that reports every change on its own does not need a poll
        every few seconds: a slow poll is enough to reconcile anything the
        push missed, and it also gives the amplifier a quiet period in which
        its Auto Power Down timer can engage.
        """
        if push_updates:
            return max(poll_interval, MIN_PUSH_POLL_INTERVAL)
        return poll_interval

    async def _async_setup(self) -> None:
        """Open the connection once before the first poll."""
        try:
            await self.api.async_connect()
        except RotelApiError as err:
            # Do not abort setup: Home Assistant prefers unavailable entities
            # over a failing config entry, so the first refresh decides.
            LOGGER.warning("Initial connection to %s failed: %s", self.api.host, err)
        if self.push_updates:
            self.async_start_listener()
        # Restore the per-source volumes remembered before the last restart,
        # so returning to an input still brings its level back.
        loaded = await self._store.async_load()
        if isinstance(loaded, dict):
            self._source_volumes = {
                str(source): float(volume)
                for source, volume in loaded.items()
                if isinstance(volume, (int, float))
            }

    async def _async_persist_source_volumes(self) -> None:
        """Write the remembered per-source volumes to storage."""
        await self._store.async_save(self._source_volumes)

    async def _async_update_data(self) -> RotelData:
        """Fetch the state of the amplifier."""
        try:
            status = await self.api.async_get_status()
        except RotelApiConnectionError as err:
            self.consecutive_failures += 1
            raise UpdateFailed(f"Connection to {self.api.host} failed: {err}") from err
        except RotelApiProtocolError as err:
            self.consecutive_failures += 1
            raise UpdateFailed(f"Unexpected reply from {self.api.host}: {err}") from err
        except RotelApiError as err:  # pragma: no cover - defensive
            self.consecutive_failures += 1
            raise UpdateFailed(f"Error talking to {self.api.host}: {err}") from err

        self.consecutive_failures = 0

        if not status.has_state:
            raise UpdateFailed(
                f"{self.api.host} did not report its power state; is the port "
                f"{self.api.port} a Rotel control port?"
            )

        if status.unsupported:
            LOGGER.debug("%s does not answer: %s", self.model.name, ", ".join(status.unsupported))
        return RotelData.from_status(status)

    # --- unsolicited reports ---------------------------------------------

    @callback
    def async_start_listener(self) -> None:
        """Start following what the amplifier reports without being asked.

        The task belongs to the config entry, so unloading the entry stops it
        even while Home Assistant itself is shutting down.
        """
        if self._listener is not None or not self.push_updates:
            return
        self._listener = self.config_entry.async_create_background_task(
            self.hass,
            self._async_listen(),
            name=f"{self.config_entry.title} Rotel reports",
            eager_start=False,
        )

    @property
    def listening(self) -> bool:
        """True while the task that follows the device reports is running."""
        task = self._listener
        return task is not None and not task.done()

    @callback
    def _async_apply_debounced(self) -> None:
        """Apply accumulated push updates after debounce delay."""
        if self._pending_push is None:
            return
        decoded = self._pending_push
        self._pending_push = None
        self._debounce_handle = None
        self.push_reports += 1
        updated = self.known_state.apply(**decoded)
        self._origin = ORIGIN_PUSH
        self.async_set_updated_data(updated)

    @callback
    def _async_schedule_debounced(self, decoded: dict[str, Any]) -> None:
        """Accumulate decoded fields and schedule a debounced update."""
        if self._pending_push is None:
            self._pending_push = decoded
        else:
            self._pending_push.update(decoded)
        if self._debounce_handle is None:
            self._debounce_handle = self.hass.loop.call_later(
                PUSH_DEBOUNCE_SECONDS, self._async_apply_debounced
            )

    async def _async_listen(self) -> None:
        """Apply every report the device sends, for as long as we are loaded."""
        while True:
            if (batch := await self.api.async_next_push()) is None:
                # The connection is gone. The poll re-opens it, and it keeps the
                # entities correct in the meantime.
                LOGGER.debug("Reports of %s stopped", self.api.host)
                continue
            try:
                self.async_apply_reported(batch)
            except Exception:
                # The listener may not die: a report we cannot apply is one
                # update that is lost, not a broken integration.
                LOGGER.exception("Rotel: cannot apply the report %s", batch)

    @callback
    def async_apply_reported(self, fields: Mapping[str, str]) -> None:
        """Publish a report of the device as the current state.

        Only the reported fields are replaced, so a device that reports the
        volume of a knob turn leaves everything else it told us alone.
        Updates are debounced to prevent UI flickering from rapid reports.
        """
        decoded = {
            attribute: value
            for attribute, value in self.api.decode_fields(fields).items()
            if attribute in STATE_ATTRIBUTES
        }
        if not decoded:
            return
        self._async_schedule_debounced(decoded)

    # --- change events ---------------------------------------------------

    @callback
    def async_track_changes(self) -> None:
        """Announce every change the amplifier makes by itself.

        Called once the platforms are set up, so this listener runs after the
        entity ones: an event that reports a state the entities do not show
        yet would be worse than no event at all. The snapshot of the first
        refresh is the state to compare the next one against.
        """
        if self.data is not None:
            self._reported = self.data
        self.config_entry.async_on_unload(self.async_add_listener(self._async_track))

    @callback
    def _async_track(self) -> None:
        """Fire an event for every change this coordinator published.

        Registered as a coordinator listener so the entities have already been
        updated when an automation reacts: an event that reports a state the
        entities do not show yet is worse than no event at all.
        """
        current = self.data
        previous, self._reported = self._reported, current
        origin, self._origin = self._origin, ORIGIN_POLL
        if previous is None or current is None or origin == ORIGIN_COMMAND:
            # The snapshot we compared with is the first one, and a change Home
            # Assistant caused itself is nothing new to an automation.
            return
        if changed := changed_fields(previous, current):
            self.push_events += 1
            self.hass.bus.async_fire(
                EVENT_COMMAND_RECEIVED,
                {
                    "device_id": self._device_registry_id,
                    "entry_id": self.config_entry.entry_id,
                    "host": self.api.host,
                    "port": self.api.port,
                    "origin": origin,
                    "changes": {
                        attribute: {
                            "old": _plain(before),
                            "new": _plain(after),
                        }
                        for attribute, (before, after) in changed.items()
                    },
                },
            )

    @property
    def _device_registry_id(self) -> str | None:
        """Id of the amplifier in the device registry, if it is registered."""
        if self._device_id is None:
            device = dr.async_get(self.hass).async_get_device(identifiers={(DOMAIN, self.api.host)})
            if device is not None:
                self._device_id = device.id
        return self._device_id

    async def async_shutdown(self) -> None:
        """Stop following the device reports together with the scheduled refreshes."""
        await super().async_shutdown()
        task, self._listener = self._listener, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._debounce_handle is not None:
            self._debounce_handle.cancel()
            self._debounce_handle = None
        self._pending_push = None

    # --- helpers for the entity platforms --------------------------------

    @property
    def known_state(self) -> RotelData:
        """Last known state, empty while no poll has succeeded yet.

        Services may be called before the first update completes, so the
        optimistically updated values must not assume ``data`` is set.
        """
        return self.data if self.data is not None else RotelData()

    @callback
    def _async_apply_command(self, data: RotelData) -> None:
        """Publish the result of a command Home Assistant sent itself.

        The state moves right away so the entities follow the user's action,
        but no event is fired: the change came from here, and the automation
        that asked for it knows about it.
        """
        self._origin = ORIGIN_COMMAND
        self.async_set_updated_data(data)

    @callback
    def _async_apply_setting(self, data: RotelData, applied: Applied[Any]) -> None:
        """Publish a setting from the answer of the amplifier to it.

        What the amplifier reports about a command it has just accepted is
        the freshest state available, so nothing is asked again: a poll that
        runs while the change is still being applied reads the value from
        *before* it and would put the old one back into the user interface,
        which is how the tone controls used to snap back right after a change.
        A value the amplifier never confirmed is reconciled by the next
        scheduled poll instead, which is not in a hurry.
        """
        self._async_apply_command(data)
        if not applied.confirmed:
            LOGGER.debug(
                "%s did not confirm %r; waiting for the next poll to agree",
                self.api.host,
                applied.value,
            )

    async def async_set_power(self, power: bool) -> None:
        """Switch the amplifier on/off and refresh."""
        await self.api.async_set_power(power)
        known = self.known_state
        self._async_apply_command(known.apply(power=power, mute=False if power else known.mute))
        await self.async_request_refresh()

    async def async_set_volume(self, volume_db: float) -> None:
        """Set the volume and refresh.

        A unit that reports its volume as fixed (``volume=fix``) has pinned the
        level itself — a fixed-volume / pass-through input — so a change from
        Home Assistant is dropped instead of pretending to move a level the
        amplifier is not at.
        """
        if self.known_state.is_volume_fixed:
            LOGGER.warning(
                "%s has a fixed volume (VOL FIX); ignoring the request for %.1f dB",
                self.api.host,
                volume_db,
            )
            return
        applied = await self.api.async_set_volume(volume_db)
        # The raw position of the volume scale is only known here, and the
        # attribute should not wait for the next poll to catch up with it.
        self._async_apply_command(
            self.known_state.apply(volume_db=applied, volume_raw=self.api.values.get(VOLUME))
        )
        await self.async_request_refresh()

    async def async_set_mute(self, mute: bool) -> None:
        """Mute/unmute and refresh."""
        await self.api.async_set_mute(mute)
        self._async_apply_command(self.known_state.apply(mute=mute))
        await self.async_request_refresh()

    async def async_set_source(self, source: str) -> None:
        """Select an input and restore the volume last used on it.

        The volume the amplifier had on the input we leave is remembered (when
        ``remember_source_volume`` is on) so that returning to the input
        restores it. A fixed-volume input pins the amplifier's volume itself:
        entering one never restores a level the amplifier ignores, and leaving
        one restores the level that was active before it.

        The source command goes out first, and any volume restore follows it,
        so a cached ``volume=fix`` of the input that was left (dropped by the
        API) cannot be mistaken for a request the amplifier ignores.
        """
        resolved = await self.api.async_set_source(source)
        known = self.known_state
        previous = known.source

        # Remember the level the amplifier was at on the input we are leaving.
        # A fixed-volume input pins the level itself, so there is nothing to
        # remember per-source for it — saving it would only pollute the store.
        if (
            self.remember_source_volume
            and previous is not None
            and known.volume_db is not None
            and previous.fixed_volume_db is None
        ):
            self._source_volumes[previous.name] = known.volume_db
            await self._async_persist_source_volumes()

        restored: float | None = None
        if resolved.fixed_volume_db is not None:
            # Entering a fixed-volume input: the amplifier pins the volume.
            if self._volume_before_fixed is None:
                self._volume_before_fixed = known.volume_db
        elif self._volume_before_fixed is not None:
            # Leaving a fixed-volume input: restore the level that preceded it.
            restored = await self.api.async_set_volume(self._volume_before_fixed)
            self._volume_before_fixed = None
        elif self.remember_source_volume:
            # Returning to a normal input: restore its last remembered level.
            saved = self._source_volumes.get(resolved.name)
            if saved is not None:
                restored = await self.api.async_set_volume(saved)

        if restored is not None:
            known = known.apply(volume_db=restored)
        self._async_apply_command(known.apply(source=resolved))
        await self.async_request_refresh()

    async def async_set_record_source(self, source: str) -> None:
        """Select the record input and refresh."""
        resolved = await self.api.async_set_record_source(source)
        self._async_apply_command(self.known_state.apply(record_source=resolved))
        await self.async_request_refresh()

    async def async_set_tone(self, command: RotelCommand, value: float) -> None:
        """Set bass or treble in dB."""
        applied = await self.api.async_set_tone(command, value)
        attribute = "bass_db" if command is RotelCommand.BASS else "treble_db"
        self._async_apply_setting(self.known_state.apply(**{attribute: applied.value}), applied)
        self._async_warn_bypassed_tone(attribute, applied)

    def _async_warn_bypassed_tone(self, attribute: str, applied: Applied[Any]) -> None:
        """Say why a tone control can be ignored, because a Rotel does that.

        The tone block is bypassed at the factory on these units, and the
        documentation is explicit that the block being out of the signal path
        means a bass or treble command is not applied — which looks exactly
        like a broken integration. The state is corrected by the next poll
        either way; this only makes the cause findable.
        """
        if applied.confirmed or not self.model.tone_bypass:
            return
        LOGGER.warning(
            "%s ignored the %s command. Rotel amplifiers leave the tone block "
            "bypassed at the factory and ignore bass/treble until it is switched "
            "back in — check the tone bypass switch (MENU -> TONE BYPASS -> OFF on "
            "the amplifier).",
            self.api.host,
            attribute.removesuffix("_db"),
        )

    async def async_set_balance(self, balance: float) -> None:
        """Set the channel balance."""
        applied = await self.api.async_set_balance(balance)
        self._async_apply_setting(self.known_state.apply(balance=applied.value), applied)
        if not applied.confirmed:
            LOGGER.warning(
                "%s ignored the balance command, which happens on a unit whose "
                "tone block is still set up differently than its profile",
                self.api.host,
            )

    async def async_set_tone_bypass(self, bypass: bool) -> None:
        """Bypass or re-enable the tone block."""
        applied = await self.api.async_set_tone_bypass(bypass)
        self._async_apply_setting(self.known_state.apply(tone_bypass=applied.value), applied)

    async def async_set_speaker(self, group: str, enabled: bool) -> None:
        """Switch a speaker group."""
        applied = await self.api.async_set_speaker(group, enabled)
        speaker_a, speaker_b = applied.value
        # The amplifier answers with the state of both groups, so both follow
        # from one command. The group it did not talk about keeps its value.
        self._async_apply_setting(
            self.known_state.apply(speaker_a=speaker_a, speaker_b=speaker_b), applied
        )

    async def async_set_dimmer(self, level: float) -> None:
        """Set the display brightness."""
        applied = await self.api.async_set_dimmer(level)
        self._async_apply_setting(self.known_state.apply(dimmer=applied.value), applied)


__all__ = (
    "RotelConfigEntry",
    "RotelCoordinator",
    "RotelData",
    "changed_fields",
)
