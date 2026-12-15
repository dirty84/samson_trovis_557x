"""Standalone tests for the old-firmware compatibility layer (fw200_compat.py).

No Home Assistant, Modbus backend or TROVIS library is required: the lazy
imports inside the module are served by small stand-in modules.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any

import pytest

_PATH = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "samson_trovis_557x"
    / "fw200_compat.py"
)


# --- stand-in libraries --------------------------------------------------------


class ModbusError(Exception):
    pass


class ModbusConnectionError(ModbusError):
    pass


class ModbusTimeoutError(ModbusError, TimeoutError):
    pass


class ModbusProtocolError(ModbusError):
    pass


class ModbusDesyncError(ModbusProtocolError):
    pass


class ModbusExceptionError(ModbusError):
    def __init__(self, exception_code: int, message: str = "") -> None:
        self.exception_code = exception_code
        super().__init__(message or f"exception code {exception_code}")


class TrovisValueValidationError(ValueError):
    pass


class TrovisWriteVerificationError(RuntimeError):
    pass


class _Component:
    @staticmethod
    async def write(component: Any, field: str, value: Any) -> None:
        await component.fake_write(field, value)


async def _ensure_writing_enabled(unit: Any, access_code: int) -> None:
    unit.access_codes.append(access_code)


@pytest.fixture
def compat(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Load fw200_compat against stand-in libraries with fast timings."""
    mc = types.ModuleType("modbus_connection")
    for cls in (
        ModbusError,
        ModbusConnectionError,
        ModbusTimeoutError,
        ModbusProtocolError,
        ModbusDesyncError,
        ModbusExceptionError,
    ):
        setattr(mc, cls.__name__, cls)
    mc_model = types.ModuleType("modbus_connection.model")
    mc_model.Component = _Component
    tm = types.ModuleType("trovis_modbus")
    tm.TrovisValueValidationError = TrovisValueValidationError
    tm.TrovisWriteVerificationError = TrovisWriteVerificationError
    tm_dm = types.ModuleType("trovis_modbus.data_model")
    tm_dm.async_ensure_writing_enabled = _ensure_writing_enabled
    for name, module in (
        ("modbus_connection", mc),
        ("modbus_connection.model", mc_model),
        ("trovis_modbus", tm),
        ("trovis_modbus.data_model", tm_dm),
    ):
        monkeypatch.setitem(sys.modules, name, module)

    spec = importlib.util.spec_from_file_location("trovis_fw200_compat", _PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.VERIFY_TIMEOUT_SECONDS = 0.05
    module.VERIFY_INTERVAL_SECONDS = 0.01
    return module


# --- fake heating circuit ---------------------------------------------------------


class FakeCircuit:
    """Rk1 on FW 2.00: no active_mode, ownership coil and status coils readable.

    ``on_write`` decides how the controller reacts to the mode command.
    Ownership follows the library convention: True = AUTARK, False = GLT.
    """

    def __init__(
        self,
        *,
        ownership: bool = True,
        on_write: dict[str, Any] | None = None,
        write_errors: list[Exception] | None = None,
        active_mode: bool = False,
    ) -> None:
        fields = ["mode", "mode_control_autonomous", "standby"]
        fields += ["day_active", "night_active"]
        if active_mode:
            fields.append("active_mode")
        self.resolved_fields = {name: object() for name in fields}
        self.state: dict[str, Any] = {
            "mode_control_autonomous": ownership,
            "mode": 1,
            "standby": False,
            "day_active": False,
            "night_active": True,
        }
        self.on_write = on_write or {}
        self.write_errors = list(write_errors or [])
        self.writes: list[tuple[str, Any]] = []
        self.modbus_unit = types.SimpleNamespace(access_codes=[])

    @property
    def mode_control_autonomous(self) -> bool | None:
        return self.state["mode_control_autonomous"]

    def _validated_operating_mode(self, value: Any) -> int:
        return int(value)

    async def _read_datapoint_now(self, field: str) -> tuple[Any, None]:
        return self.state[field], None

    async def fake_write(self, field: str, value: Any) -> None:
        self.writes.append((field, value))
        self.state.update(self.on_write)
        if self.write_errors:
            raise self.write_errors.pop(0)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


# --- operating mode ---------------------------------------------------------------


def test_fallback_needed_only_without_active_mode(compat: Any) -> None:
    assert compat.needs_mode_fallback(FakeCircuit()) is True
    assert compat.needs_mode_fallback(FakeCircuit(active_mode=True)) is False
    assert compat.needs_mode_fallback(object()) is False


@pytest.mark.parametrize(
    ("requested", "kwargs", "expected"),
    [
        # Field data FW 2.00: standby bit stays 0, night follows the program,
        # but ownership flips AUTARK -> GLT.
        (
            2,
            dict(ownership_before=True, ownership=False, readback=None)
            | dict(standby=False, day=False, night=True),
            "ownership",
        ),
        # DAY from an earlier GLT standby: ownership unchanged, day bit set.
        (
            4,
            dict(ownership_before=False, ownership=False, readback=None)
            | dict(standby=False, day=True, night=False),
            "status",
        ),
        # GLT -> GLT without status evidence, command register reads back.
        (
            2,
            dict(ownership_before=False, ownership=False, readback=2)
            | dict(standby=False, day=False, night=True),
            "readback",
        ),
        # GLT -> GLT, nothing confirms the new mode.
        (
            2,
            dict(ownership_before=False, ownership=False, readback=4)
            | dict(standby=False, day=True, night=False),
            None,
        ),
        # Controller still AUTARK: command not accepted.
        (
            2,
            dict(ownership_before=True, ownership=True, readback=2)
            | dict(standby=False, day=False, night=True),
            None,
        ),
        # Day bit alone is not enough while the standby bit is set.
        (
            4,
            dict(ownership_before=False, ownership=None, readback=None)
            | dict(standby=True, day=True, night=False),
            None,
        ),
    ],
)
def test_confirmation_matrix(
    compat: Any, requested: int, kwargs: dict[str, Any], expected: str | None
) -> None:
    assert compat.confirmation(requested, **kwargs) == expected


def test_standby_confirmed_by_ownership_and_written_once(compat: Any) -> None:
    circuit = FakeCircuit(
        ownership=True,
        on_write={"mode_control_autonomous": False, "mode": 2},
    )
    evidence = run(
        compat.async_set_mode_without_active_mode(circuit, 2, access_code=1234)
    )
    assert evidence == "ownership"
    assert circuit.writes == [("mode", 2)]
    assert circuit.modbus_unit.access_codes == [1234]
    assert compat.commanded_mode(circuit) == 2

    # Auto-autark fallback or a release hands control back to the TROVIS.
    circuit.state["mode_control_autonomous"] = True
    assert compat.commanded_mode(circuit) is None
    circuit.state["mode_control_autonomous"] = False
    assert compat.commanded_mode(circuit) is None  # forgotten, not resurrected


def test_acknowledged_but_unconfirmed_is_not_repeated(compat: Any) -> None:
    circuit = FakeCircuit(ownership=True)  # controller ignores the command
    with pytest.raises(TrovisWriteVerificationError):
        run(compat.async_set_mode_without_active_mode(circuit, 2, access_code=1))
    assert circuit.writes == [("mode", 2)]
    assert compat.commanded_mode(circuit) is None


def test_lost_response_is_checked_before_any_retry(compat: Any) -> None:
    circuit = FakeCircuit(
        ownership=True,
        on_write={"mode_control_autonomous": False},
        write_errors=[ModbusTimeoutError("write_register(105): timeout")],
    )
    evidence = run(compat.async_set_mode_without_active_mode(circuit, 2, access_code=1))
    assert evidence == "ownership"
    assert circuit.writes == [("mode", 2)]


def test_lost_response_without_effect_is_retried_once(compat: Any) -> None:
    circuit = FakeCircuit(
        ownership=True,
        write_errors=[
            ModbusTimeoutError("timeout 1"),
            ModbusTimeoutError("timeout 2"),
        ],
    )
    with pytest.raises(TrovisWriteVerificationError):
        run(compat.async_set_mode_without_active_mode(circuit, 2, access_code=1))
    assert circuit.writes == [("mode", 2), ("mode", 2)]


def test_automatic_is_left_to_the_library_release(compat: Any) -> None:
    circuit = FakeCircuit()
    with pytest.raises(TrovisValueValidationError):
        run(compat.async_set_mode_without_active_mode(circuit, 1, access_code=1))
    assert circuit.writes == []


def test_forget_commanded_mode(compat: Any) -> None:
    circuit = FakeCircuit(
        ownership=True,
        on_write={"mode_control_autonomous": False},
    )
    run(compat.async_set_mode_without_active_mode(circuit, 4, access_code=1))
    assert compat.commanded_mode(circuit) == 4
    compat.forget_commanded_mode(circuit)
    assert compat.commanded_mode(circuit) is None


# --- malformed exception replies ---------------------------------------------------


def test_garbled_block_is_recovered_from_call_prefix(compat: Any) -> None:
    err = ModbusProtocolError("read_coils(401, 13): Invalid response")
    assert compat.garbled_block(err) == ("coil", 401, 13)
    err = ModbusProtocolError("read_holding_registers(1099, 5): bad CRC")
    assert compat.garbled_block(err) == ("holding", 1099, 5)


@pytest.mark.parametrize(
    "error",
    [
        ModbusDesyncError("read_coils(401, 13): reply to another request"),
        ModbusExceptionError(2, "read_coils(401, 13): exception code 2"),
        ModbusTimeoutError("read_coils(401, 13): timeout"),
        ModbusProtocolError("read_coils(401, 0): empty"),
        ModbusProtocolError("write_coil(89, True): bad"),
    ],
)
def test_garbled_block_ignores_other_errors(compat: Any, error: Exception) -> None:
    assert compat.garbled_block(error) is None


class FakeUnit:
    """Answers single coil reads from a per-address script of outcomes."""

    def __init__(self, script: dict[int, list[Any]]) -> None:
        self.script = {address: list(items) for address, items in script.items()}
        self.calls: list[int] = []

    async def read_coils(self, address: int, count: int) -> list[bool]:
        assert count == 1
        self.calls.append(address)
        outcome = self.script[address].pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return [outcome]


def test_garbled_addresses_need_repeated_failures(compat: Any) -> None:
    garbled = ModbusProtocolError("read_coils: junk")
    unit = FakeUnit(
        {
            401: [garbled, garbled],  # unsupported
            402: [garbled, True],  # transient junk, then a real answer
            403: [ModbusExceptionError(2), ModbusExceptionError(2)],
            404: [False],  # supported
        }
    )
    refused = run(
        compat.async_confirm_garbled_addresses(unit, "coil", 401, 4, settle_seconds=0)
    )
    assert refused == {401, 403}
    assert unit.calls == [401, 401, 402, 402, 403, 403, 404]


@pytest.mark.parametrize(
    "error",
    [
        ModbusTimeoutError("timeout"),
        ModbusDesyncError("other request"),
        ModbusExceptionError(4),
    ],
)
def test_link_problems_abort_garbled_learning(compat: Any, error: Exception) -> None:
    unit = FakeUnit({401: [error]})
    with pytest.raises(ModbusError):
        run(
            compat.async_confirm_garbled_addresses(
                unit, "coil", 401, 1, settle_seconds=0
            )
        )
