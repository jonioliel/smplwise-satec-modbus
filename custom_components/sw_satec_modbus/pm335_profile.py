"""Read-only native integer profiles for SATEC PRO devices."""

from .profiles import (
    Measurements,
    MeterIdentity,
    RegisterDataError,
    RegisterReader,
    UnsupportedMeterError,
    _read_identification,
    _read_pt_ratio,
    _read_words,
    async_read_electrical_measurements,
)

__all__ = [
    "async_read_em235_identity",
    "async_read_pm17x_pro_identity",
    "async_read_pm335_identity",
    "async_read_pm335_measurements",
    "async_read_pm335_pro_identity",
    "async_read_pmu_pro_identity",
]

# SATEC EM235/PM335 PRO Modbus Guide BG0613 Rev. A8, sections 3.4 and 3.7.
# This profile shares the native low-word-first measurement map in profiles.py.
_PM335_MODEL_ID = 13550
_EM235_MODEL_ID = 13250
_PM17X_PRO_MODEL_ID = 17550
_CURRENT_INPUT_RANGE = 46116
_PT_RATIO = 46209
_ENERGY_DECIMALS = 46258
_PMU_PRO_MODEL_ID = 23000
_PMU_PRO_REGISTER_FORMAT = 246


async def async_read_pm335_identity(read: RegisterReader) -> MeterIdentity:
    """Validate the PM335 PRO model and its current range and scaling settings."""
    return await _read_pro_identity(read, _PM335_MODEL_ID, (5,))


async def async_read_pm335_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Read the PM335 PRO identity for either documented input range."""
    return await _read_pro_identity(read, _PM335_MODEL_ID)


async def async_read_em235_identity(read: RegisterReader) -> MeterIdentity:
    """Read the EM235 PRO identity for either documented input range."""
    return await _read_pro_identity(read, _EM235_MODEL_ID)


async def async_read_pm17x_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Verify the PM172, PM174 or PM175 PRO family documented in BG0658 Rev. A1."""
    return await _read_pro_identity(read, _PM17X_PRO_MODEL_ID)


async def async_read_pmu_pro_identity(read: RegisterReader) -> MeterIdentity:
    """Verify the PMU PRO native integer analog map documented in BG0650 Rev. A4."""
    identification = await _read_identification(read, (_PMU_PRO_MODEL_ID,))
    (register_format,) = await _read_words(read, _PMU_PRO_REGISTER_FORMAT, 1)
    # PMU format bits 0–1 select analog values. Bits 2–3 select unused counters.
    if register_format & 0b11:
        raise RegisterDataError(
            "Register 246: PMU PRO requires the 32-bit integer analog format"
        )
    pt_ratio_tenths = await _read_pt_ratio(read, _PT_RATIO)
    return MeterIdentity(*identification, pt_ratio_tenths, supports_energy=False)


async def _read_pro_identity(
    read: RegisterReader, model_id: int, allowed_ranges: tuple[int, ...] = (1, 5)
) -> MeterIdentity:
    identification = await _read_identification(read, (model_id,))
    (current_range,) = await _read_words(read, _CURRENT_INPUT_RANGE, 1)
    if current_range not in allowed_ranges:
        supported = " or ".join(str(value) for value in allowed_ranges)
        raise UnsupportedMeterError(
            f"Expected {supported} A current inputs, received {current_range} A"
        )
    pt_ratio_tenths = await _read_pt_ratio(read, _PT_RATIO)
    (energy_decimals,) = await _read_words(read, _ENERGY_DECIMALS, 1)
    if not 0 <= energy_decimals <= 3:
        raise RegisterDataError(f"Register {_ENERGY_DECIMALS}: invalid energy decimal places")
    return MeterIdentity(
        *identification,
        pt_ratio_tenths,
        phase_energy_enabled=True,
        energy_decimals=energy_decimals,
    )


async def async_read_pm335_measurements(
    read: RegisterReader, identity: MeterIdentity, *, phases: tuple[int, ...] = (1, 2, 3)
) -> Measurements:
    """Read documented integer registers after PAS Integer mode is confirmed."""
    values = await async_read_electrical_measurements(read, identity, phases=phases)
    if not 0 <= values["frequency", None] <= 100 or any(
        not -100 <= values["power_factor", phase] <= 100 for phase in (None, *phases)
    ):
        raise RegisterDataError(
            "Frequency or power factor is outside the PRO integer register range. "
            "Verify that 32-bit analog and energy formats are Integer in PAS."
        )
    return values
