"""Read-only identity and 32-bit scale settings for PM180, EM720 and EM920."""

from .profiles import (
    MeterIdentity,
    RegisterDataError,
    RegisterReader,
    UnsupportedMeterError,
    _read_identification,
    _read_pt_ratio,
    _read_words,
)

# BG0527 Rev. A112, BG0457 Rev. A11, and BG0484 Rev. A6, Device Setup.
# The telemetry layout is identical to the shared native 32-bit reader.
_PT_RATIO = 46209
_ENERGY_DECIMALS = 46258
_EM720_ENERGY_BASIS = 46266


async def async_read_pm180_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM180 and read its programmable energy decimal places."""
    identification = await _read_identification(read, (18000,))
    pt_ratio = await _read_pt_ratio(read, _PT_RATIO)
    (energy_decimals,) = await _read_words(read, _ENERGY_DECIMALS, 1)
    if not 0 <= energy_decimals <= 3:
        raise RegisterDataError(f"Register {_ENERGY_DECIMALS}: invalid PM180 energy decimals")
    return MeterIdentity(*identification, pt_ratio, energy_decimals=energy_decimals)


async def async_read_em720_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm an EM720 using the native 32-bit primary-energy registers."""
    identification = await _read_identification(read, (72000,))
    _, _, firmware, build = identification
    if not 2600 <= firmware <= 2699 or not 1 <= build <= 99:
        raise UnsupportedMeterError(f"Unsupported EM720 firmware {firmware}.{build}")

    pt_ratio = await _read_pt_ratio(read, _PT_RATIO)
    # The guide dates both programmable fields to V26.XX.28. Older firmware
    # uses the documented fixed 0.1 kWh step and has no secondary option.
    energy_decimals = 1
    if build >= 28:
        (energy_basis,) = await _read_words(read, _EM720_ENERGY_BASIS, 1)
        if energy_basis == 1:
            raise UnsupportedMeterError("EM720 secondary energy readings are not supported")
        if energy_basis != 0:
            raise RegisterDataError(f"Register {_EM720_ENERGY_BASIS}: invalid EM720 energy basis")
        (energy_decimals,) = await _read_words(read, _ENERGY_DECIMALS, 1)
        if not 1 <= energy_decimals <= 4:
            raise RegisterDataError(f"Register {_ENERGY_DECIMALS}: invalid EM720 energy decimals")
    return MeterIdentity(*identification, pt_ratio, energy_decimals=energy_decimals)


async def async_read_em920_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a regular EM920, which has fixed energy and power resolution."""
    identification = await _read_identification(read, (92000,))
    _, _, firmware, build = identification
    # BG0482 Rev. A5 identifies V28.X1 as the regular meter and V28.X2 as
    # EM920-CN, whose secondary metering and scaling must not be mixed with it.
    if not 2800 <= firmware <= 2899 or firmware % 10 != 1:
        raise UnsupportedMeterError(f"Unsupported EM920 firmware {firmware}.{build}")
    pt_ratio = await _read_pt_ratio(read, _PT_RATIO)
    return MeterIdentity(*identification, pt_ratio, energy_decimals=1)
