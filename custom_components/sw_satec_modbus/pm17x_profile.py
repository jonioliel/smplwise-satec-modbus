"""Read the native 32-bit PM172-N, PM174 and PM175 measurement settings."""

from .profiles import (
    MeterIdentity,
    RegisterDataError,
    RegisterReader,
    _read_identification,
    _read_pt_ratio,
    _read_words,
)


async def _read_pm17x_identity(read: RegisterReader, model_id: int) -> MeterIdentity:
    # PM17x Modbus guides, device setup and data units sections.
    # The ratio here determines register resolution. Voltage and power values
    # already include the scaling to the primary side.
    identification = await _read_identification(read, (model_id,))
    pt_ratio = await _read_pt_ratio(read, 2305)
    (pt_multiplier,) = await _read_words(read, 2324, 1)
    if pt_multiplier not in (1, 10):
        raise RegisterDataError("Register 2324: invalid PT ratio multiplier")
    supports_energy = model_id != 17210
    phase_energy_mode = 0
    if supports_energy:
        (phase_energy_mode,) = await _read_words(read, 2378, 1)
        if phase_energy_mode not in (0, 1):
            raise RegisterDataError("Register 2378: invalid phase energy setting")
    return MeterIdentity(
        *identification,
        pt_ratio * pt_multiplier,
        phase_energy_enabled=bool(phase_energy_mode),
        energy_decimals=0,
        supports_energy=supports_energy,
    )


async def async_read_pm172p_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM172P without assuming it implements energy counters."""
    return await _read_pm17x_identity(read, 17210)


async def async_read_pm172e_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM172E and read its measurement settings."""
    return await _read_pm17x_identity(read, 17220)


async def async_read_pm172eh_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM172EH and read its measurement settings."""
    return await _read_pm17x_identity(read, 17230)


async def async_read_pm174_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM174 by its exact model ID and read its measurement settings."""
    return await _read_pm17x_identity(read, 17400)


async def async_read_pm175_identity(read: RegisterReader) -> MeterIdentity:
    """Confirm a PM175 by its exact model ID and read its measurement settings."""
    return await _read_pm17x_identity(read, 17500)
