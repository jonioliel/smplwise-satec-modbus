# SW SATEC Modbus

SW SATEC Modbus reads electricity meters through Modbus TCP and exposes each logical meter as a separate Home Assistant device. Its total and L1/L2/L3 sensors appear on the same device. Home Assistant manages the connection and its request queue.

For Kamstrup meters on a wired M-Bus network, see [SW Kamstrup M-Bus](integrations/kamstrup/README.md) for its package and setup.

## 32-bit electricity profiles

| Meter | Measurements |
| --- | --- |
| BFM II, BFM-DFR, BFM036, BFM136 | Meter-level and per-phase readings and total import/export kWh. BFM-DFR uses the electrical registers in the BFM II guide. |
| EM133, EM133-R | Electrical readings and total import/export kWh. Optional phase import/export energy when enabled in the meter. |
| PM130 PLUS P/A/E/EH, PM135 P/A/E/EH, PM135EH-5 | Electrical readings in supported AC configurations. E and EH include total import/export kWh and optional phase import kWh. The workbook-specific PM135EH-5 verifies the 5 A input. |
| PM172 P/E/EH, PM174, PM175 | Electrical readings. PM172E/EH, PM174 and PM175 include total import/export kWh and optional phase import energy. |
| PM180 and EDL180, EM720, EM920 | Standard electrical readings and total import/export kWh. EDL180 uses the PM180 identity. EM720 supports the documented primary-energy mode and EM920 supports the regular firmware family. |
| EM235 PRO, PM172/174/175 PRO, PM335 PRO, PM335-5 | Native 32-bit electrical readings and total import/export kWh with automatic format detection. The PM335-5 workbook profile verifies the 5 A input. |
| PMU PRO | Electrical measurements in the documented integer mode. This unit does not expose cumulative kWh in the integration. |

Measurements use the manufacturer's 32-bit maps. The integration reads Modbus TCP, including through an RTU-to-TCP gateway, and checks the reported device identity before publishing values. EM132, EM920-CN and other revisions without a confirmed map or identity for this integration are pending. Thermal meters still need their site-specific ETC-II mapping.

For EM235, PM17x PRO and PM335, the integration detects Integer and Float32 independently for analog readings and energy. It checks the line frequency encoding, validates energy against the configured resolution and rollover, and uses the compact counter registers to corroborate Float32 totals where the rollover fits their eight-digit range. Confirmed 32-bit readings become available automatically for existing and newly added meters. Inconclusive values remain unavailable. A counter with the same zero representation in both formats can report zero. [SATEC PRO operation guide](https://www.satec-global.com/wp-content/uploads/2025/09/PRO_Series_Installation__Operation_Manual-1.pdf#page=144)

## Installation

Use Home Assistant Core 2026.11 or later. Go to **Settings → Marketplace → Add from link**, enter `https://github.com/jonioliel/smplwise-satec-modbus` and install **SW SATEC Modbus**. The repository root contains the Marketplace metadata.

Open **Settings → Devices & services → Add integration → SW SATEC Modbus**. Enter the gateway hostname or address and its TCP port. Then add a meter manually, upload a supported XLSX workbook, or finish and add meters later from the gateway entry.

Excel import shows eligible rows and identifies skipped meters by workbook row, name, Unit ID and reason where present. It imports the selected source endpoint and retains the existing meter for a Unit ID that has already been added. After updating an existing installation, import the same workbook again to add newly supported models. Use the meter's reconfigure action to edit an existing meter. If the diagnostic reports a serial mismatch, confirm the physical mapping and correct the meter settings. Its measurement entities stay unavailable while the serial numbers differ.

On update, existing phase sensors move to the meter device with their entity IDs, history and custom names. Empty, uncustomized phase devices are disabled and their registry records are retained. Automations that target an older phase device ID may need to target the relevant sensor entities instead.

## Polling and diagnostics

Each gateway schedules one Modbus poll at a time. Total active power defaults to 300 seconds and can use a shorter configured interval. Cumulative import/export kWh, voltage, current, frequency, phase power and other measurements have an interval of at least 300 seconds. Existing installations that used the old combined priority interval start with the new five-minute power default. The gateway skips missed deadlines and backs off failed meters. Actual cadence depends on the bus and the number of responding meters.

In the gateway's options, select **Change polling intervals** to adjust either interval. **Start fast polling** requests a temporary interval for total active power on selected meters for a fixed number of minutes. The override ends automatically or through **Stop fast polling**. The temporary override is cleared if Home Assistant restarts or the gateway reloads.

In the gateway's **Returned energy** options, clear the global checkbox to stop registering and polling returned-energy (export kWh) sensors. Select any individual meters that should still report export. Existing installations retain export by default. Re-enabling the setting keeps existing export entity IDs and history, and restores only entities disabled by this setting. The meter diagnostic reports the effective policy in `energy_export_enabled`.

The **Modbus unit** diagnostic includes `poll_status`, `last_priority_read` for total active power, `last_detail_read` for energy and the other readings, `fast_poll_until` and `fast_poll_interval`. Use these read timestamps to verify freshness even when a measurement remains at the same numeric value. For the PRO profiles with automatic detection, `analog_format` and `energy_format` report the detected formats. `format_detection_pending` indicates that a poll could not determine one or both formats. `communication_error` means a read failed to reach the unit.

## Pilot checks

Start with one confirmed Unit ID and compare the serial number, voltage, active power and increasing energy counter against a known-good reading. Check that the total and phase entities appear on the meter device, the configured meter survives a repeat import, and the values recover after a temporary loss of communication. Only add more meters after the shared gateway's response times and polling interval are understood.

Run the offline tests with Python and the workbook libraries declared in the integration manifest.

```sh
python -m unittest discover -s tests -v
```
