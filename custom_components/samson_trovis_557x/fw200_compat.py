"""Compatibility layer for old TROVIS firmware (verified on 5573-0001 FW 2.00).

Kept free of Home Assistant imports so it can be unit-tested directly. The
Modbus and TROVIS libraries are imported lazily inside the functions, so the
module also loads in the standalone test environment.

1. Operating-mode commands without the effective-mode register
---------------------------------------------------------------
trovis-modbus verifies STANDBY/DAY/NIGHT through ``active_mode``
(HR40074 + Rk index). FW 2.00 does not implement HR40074..HR40077, so the
library stops before writing anything (``unknown field 'active_mode'``).
Releasing ownership back to AUTARK works without that register since
trovis-modbus 3.2.2, so only the external command needs this fallback.

Field data from a 5573 FW 2.00 (Dec 2026) shows that the status coils
CL1001 ff. are *not* a reliable confirmation on this firmware: during a GLT
standby the standby bit (CL1009) mostly stayed 0 while the night bit kept
following the time program. The ownership coil (CL90 + 2*(Rk-1)) was always
correct. A command therefore counts as confirmed if

* the status coils show the requested mode (``"status"``), or
* ownership is GLT and it changed from AUTARK after this command
  (``"ownership"``), or
* ownership is GLT and the command register reads back the requested mode
  (``"readback"``).

A successful command write is sent exactly once. Only a lost write response
(timeout) is retried, and only after the full confirmation window.

2. Malformed exception replies for unsupported coils
----------------------------------------------------
FW 2.00 answers reads of unsupported coils with a broken exception frame
(wrong exception byte, the CRC of the 0x02 frame, then >200 bytes of buffer
junk). The Modbus backend raises ``ModbusProtocolError`` that carries only the
call prefix, e.g. ``read_coils(401, 13): ...``. ``garbled_block`` maps that
back to the refused block, and ``async_confirm_garbled_addresses`` confirms
every address on its own, so the firmware-bound automatic exclusions can
learn it like a clean 0x02 reply.

3. Last commanded mode
----------------------
Without ``active_mode`` the integration cannot show which external mode is
active while ownership is GLT. The last mode commanded through Home Assistant
is remembered per circuit and shown only while ownership is still GLT.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable
from time import monotonic
from typing import Any, Literal
from weakref import WeakKeyDictionary

_LOGGER = logging.getLogger(__name__)

# OperatingMode values (trovis_modbus.enums.OperatingMode).
AUTOMATIC = 1
STANDBY = 2
DAY = 4
NIGHT = 5

# External commands this fallback writes. AUTOMATIC is a release to AUTARK and
# is handled by the library itself.
FALLBACK_MODES = frozenset({STANDBY, DAY, NIGHT})

# Confirmation window after one command write. The ownership coil follows
# within a few seconds even behind a slow serial/TCP bridge.
VERIFY_TIMEOUT_SECONDS = 20.0
VERIFY_INTERVAL_SECONDS = 2.0
WRITE_RETRIES = 1

# A malformed FW 2.00 reply is followed by ~100 ms of junk bytes. Wait before
# each probe so the residue cannot corrupt the next answer.
GARBLED_SETTLE_SECONDS = 0.3
# An address counts as unsupported only if it fails this many times in a row.
GARBLED_CONFIRMATIONS = 2
# Same safety limit as trovis_modbus.utils.MAX_DIAGNOSTIC_BLOCK_SIZE.
MAX_GARBLED_BLOCK_SIZE = 125

Evidence = Literal["status", "ownership", "readback"]
Space = Literal["holding", "coil"]

_CALL_PREFIX = re.compile(r"^(read_holding_registers|read_coils)\((\d+), (\d+)\)")
_SPACE_BY_READER: dict[str, Space] = {
    "read_holding_registers": "holding",
    "read_coils": "coil",
}

_commanded: WeakKeyDictionary[Any, int] = WeakKeyDictionary()


# --- operating mode -----------------------------------------------------------


def needs_mode_fallback(circuit: Any) -> bool:
    """Return True if this circuit cannot resolve its effective-mode register."""
    resolved = getattr(circuit, "resolved_fields", None)
    if resolved is None:
        return False
    return (
        resolved.get("active_mode") is None
        and resolved.get("mode") is not None
        and resolved.get("mode_control_autonomous") is not None
    )


def status_shows(
    requested: int,
    *,
    standby: bool | None,
    day: bool | None,
    night: bool | None,
) -> bool:
    """Return True only if the status coils positively show ``requested``."""
    if requested == STANDBY:
        return standby is True
    if requested == DAY:
        return day is True and standby is False
    if requested == NIGHT:
        return night is True and standby is False
    return False


def confirmation(
    requested: int,
    *,
    ownership_before: bool | None,
    ownership: bool | None,
    readback: int | None,
    standby: bool | None,
    day: bool | None,
    night: bool | None,
) -> Evidence | None:
    """Return the strongest evidence that ``requested`` became effective.

    Ownership values follow the library: True = AUTARK, False = GLT.
    """
    if status_shows(requested, standby=standby, day=day, night=night):
        return "status"
    if ownership is not False:
        return None
    if ownership_before is True:
        return "ownership"
    if readback is not None and int(readback) == requested:
        return "readback"
    return None


async def _read_optional(circuit: Any, field: str) -> Any:
    """Read one field now; None if it is not part of the layout or unreadable."""
    from modbus_connection import ModbusProtocolError, ModbusTimeoutError

    if circuit.resolved_fields.get(field) is None:
        return None
    try:
        value, _ = await circuit._read_datapoint_now(field)
    except (ModbusTimeoutError, ModbusProtocolError) as err:
        _LOGGER.debug("%s read failed during verification: %s", field, err)
        return None
    return value


async def _async_confirm(
    circuit: Any,
    requested: int,
    ownership_before: bool | None,
    label: str,
) -> Evidence | None:
    """Poll the circuit until the command is confirmed or the window ends."""
    started = monotonic()
    snapshot: dict[str, Any] = {}
    while True:
        snapshot = {
            "ownership": await _read_optional(circuit, "mode_control_autonomous"),
            "readback": await _read_optional(circuit, "mode"),
            "standby": await _read_optional(circuit, "standby"),
            "day": await _read_optional(circuit, "day_active"),
            "night": await _read_optional(circuit, "night_active"),
        }
        evidence = confirmation(
            requested,
            ownership_before=ownership_before,
            ownership=snapshot["ownership"],
            readback=snapshot["readback"],
            standby=snapshot["standby"],
            day=snapshot["day"],
            night=snapshot["night"],
        )
        if evidence is not None:
            _LOGGER.info(
                "%s: operating mode %d confirmed via %s after %.1fs (%s)",
                label,
                requested,
                evidence,
                monotonic() - started,
                snapshot,
            )
            return evidence
        if monotonic() - started >= VERIFY_TIMEOUT_SECONDS:
            _LOGGER.warning(
                "%s: operating mode %d not confirmed within %.0fs; last readings "
                "%s (ownership before: %s)",
                label,
                requested,
                VERIFY_TIMEOUT_SECONDS,
                snapshot,
                ownership_before,
            )
            return None
        await asyncio.sleep(VERIFY_INTERVAL_SECONDS)


async def async_set_mode_without_active_mode(
    circuit: Any,
    mode: Any,
    *,
    access_code: int,
    label: str = "Rk",
) -> Evidence:
    """Write one external operating mode and confirm it without HR40074."""
    from modbus_connection import ModbusTimeoutError
    from modbus_connection.model import Component
    from trovis_modbus import (
        TrovisValueValidationError,
        TrovisWriteVerificationError,
    )
    from trovis_modbus.data_model import async_ensure_writing_enabled

    validate: Callable[[Any], Any] | None = getattr(
        circuit, "_validated_operating_mode", None
    )
    value = validate(mode) if validate is not None else mode
    requested = int(value)
    if requested not in FALLBACK_MODES:
        raise TrovisValueValidationError(
            f"{label}: operating mode {requested} cannot be confirmed on this "
            "firmware; use automatic (release) instead"
        )

    ownership_before = await _read_optional(circuit, "mode_control_autonomous")
    await async_ensure_writing_enabled(circuit.modbus_unit, access_code)

    for attempt in range(WRITE_RETRIES + 1):
        write_timed_out = False
        try:
            # Plain component write: no generic "Ebene=GLT" pre-write. A valid
            # external mode command switches ownership to GLT by itself.
            await Component.write(circuit, "mode", value)
        except ModbusTimeoutError as err:
            write_timed_out = True
            _LOGGER.warning(
                "%s: mode command timed out (attempt %d/%d), checking the "
                "controller before any retry: %s",
                label,
                attempt + 1,
                WRITE_RETRIES + 1,
                err,
            )

        evidence = await _async_confirm(circuit, requested, ownership_before, label)
        if evidence is not None:
            _commanded[circuit] = requested
            return evidence
        if not write_timed_out:
            # Acknowledged but not confirmed: never repeat an acknowledged write.
            break

    raise TrovisWriteVerificationError(
        f"{label}: operating mode {requested} was not confirmed within "
        f"{VERIFY_TIMEOUT_SECONDS:.0f}s (no status coil, ownership or readback "
        "evidence)"
    )


def commanded_mode(circuit: Any) -> int | None:
    """Return the last HA-commanded mode while ownership is still GLT."""
    ownership = getattr(circuit, "mode_control_autonomous", None)
    if ownership is not False:
        # AUTARK (or unknown): the controller runs its own program again, so a
        # remembered command no longer describes the circuit.
        if ownership is True:
            _commanded.pop(circuit, None)
        return None
    return _commanded.get(circuit)


def forget_commanded_mode(circuit: Any) -> None:
    """Drop the remembered command, e.g. after a release to AUTARK."""
    _commanded.pop(circuit, None)


# --- malformed exception replies ----------------------------------------------


def is_desync(error: BaseException) -> bool:
    """Return True for a reply that belongs to another request.

    ``ModbusDesyncError`` exists in newer modbus-connection releases only.
    """
    import modbus_connection

    desync = getattr(modbus_connection, "ModbusDesyncError", None)
    return desync is not None and isinstance(error, desync)


def garbled_block(error: BaseException) -> tuple[Space, int, int] | None:
    """Return (space, address, count) of a read refused with a broken frame."""
    from modbus_connection import ModbusProtocolError

    if not isinstance(error, ModbusProtocolError) or is_desync(error):
        # A desync is a reply to a different request, not a refused address.
        return None
    match = _CALL_PREFIX.match(str(error))
    if match is None:
        return None
    address, count = int(match.group(2)), int(match.group(3))
    if not 1 <= count <= MAX_GARBLED_BLOCK_SIZE:
        return None
    if not 0 <= address <= 0xFFFF - count + 1:
        return None
    return _SPACE_BY_READER[match.group(1)], address, count


async def async_confirm_garbled_addresses(
    unit: Any,
    space: Space,
    address: int,
    count: int,
    *,
    settle_seconds: float = GARBLED_SETTLE_SECONDS,
    confirmations: int = GARBLED_CONFIRMATIONS,
) -> frozenset[int]:
    """Probe a refused block address by address.

    An address is returned only if every one of ``confirmations`` single reads
    fails with a malformed reply or a clean 0x02. Any successful read clears
    it. Timeouts and link errors propagate, so line problems never exclude
    anything.
    """
    from modbus_connection import ModbusExceptionError, ModbusProtocolError

    if space not in ("holding", "coil"):
        raise ValueError("Only coil and holding-register reads may be diagnosed")
    if not 1 <= count <= MAX_GARBLED_BLOCK_SIZE:
        raise ValueError("Diagnostic block is outside the safety limit")
    read = unit.read_holding_registers if space == "holding" else unit.read_coils

    refused: set[int] = set()
    for candidate in range(address, address + count):
        failures = 0
        for _ in range(confirmations):
            await asyncio.sleep(settle_seconds)
            try:
                await read(candidate, 1)
            except ModbusExceptionError as err:
                if int(err.exception_code or 0) != 2:
                    raise
                failures += 1
            except ModbusProtocolError as err:
                if is_desync(err):
                    raise
                failures += 1
            else:
                break
        if failures == confirmations:
            refused.add(candidate)
    return frozenset(refused)
