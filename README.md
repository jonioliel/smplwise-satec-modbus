# SW SATEC Modbus

SW SATEC Modbus reads electricity meters through Modbus TCP and exposes each logical meter as a separate Home Assistant device. Devices with multiple phases have a child device for each configured phase. Home Assistant manages the connection and its request queue.

## 32-bit electricity profiles

| Meter | Measurements |
| --- | --- |
| BFM II, BFM-DFR, BFM036, BFM136 | Meter-level and per-phase readings and total import/export kWh. BFM-DFR uses the electrical registers in the BFM II guide. |
| EM133, EM133-R | Electrical readings and total import/export kWh. Optional phase import/export energy when enabled in the meter. |
| PM130 PLUS P/A/E/EH, PM135 P/A/E/EH, PM135EH-5 | Electrical readings in supported AC configurations. E and EH include total import/export kWh and optional phase import kWh. The workbook-specific PM135EH-5 verifies the 5 A input. |
| PM172 P/E/EH, PM174, PM175 | Electrical readings. PM172E/EH, PM174 and PM175 include total import/export kWh and optional phase import energy. |
| PM180 and EDL180, EM720, EM920 | Standard electrical readings and total import/export kWh. EDL180 uses the PM180 identity. EM720 supports the documented primary-energy mode and EM920 supports the regular firmware family. |
| EM235 PRO, PM172/174/175 PRO, PM335 PRO, PM335-5 | Electrical readings and total import/export kWh in the manufacturer's native 32-bit Integer format. The PM335-5 workbook profile verifies the 5 A input. |
| PMU PRO | Electrical measurements in the documented integer mode. This unit does not expose cumulative kWh in the integration. |

Measurements use the manufacturer's 32-bit maps. The integration reads Modbus TCP, including through an RTU-to-TCP gateway, and checks the reported device identity before publishing values. EM132, EM920-CN and other revisions without a confirmed map or identity for this integration are pending. Thermal meters still need their site-specific ETC-II mapping.

For EM235, PM17x PRO and PM335, verify in SATEC PAS that both **analog measurements and energy** use **32-bit Integer**. Select the format confirmation when importing those units, or set it later in each meter's configuration. When confirmation is absent, the meter is registered and identity diagnostics remain available. Its measurement sensors remain unavailable. [SATEC PRO operation guide](https://www.satec-global.com/wp-content/uploads/2025/09/PRO_Series_Installation__Operation_Manual-1.pdf#page=144)

## Installation

Use Home Assistant Core 2026.11 or later. Go to **Settings → Marketplace → Add from link**, enter `https://github.com/jonioliel/smplwise-satec-modbus` and install **SW SATEC Modbus**. The repository root contains the Marketplace metadata.

Open **Settings → Devices & services → Add integration → SW SATEC Modbus**. Enter the gateway hostname or address and its TCP port. Then add a meter manually, upload a supported XLSX workbook, or finish and add meters later from the gateway entry.

Excel import shows eligible rows and identifies skipped meters by workbook row, name, Unit ID and reason where present. It imports the selected source endpoint and retains the existing meter for a Unit ID that has already been added. After updating an existing installation, import the same workbook again to add newly supported models. Use the meter's reconfigure action to edit an existing meter. If the diagnostic reports a serial mismatch, confirm the physical mapping and correct the meter settings. Its measurement entities stay unavailable while the serial numbers differ.

## Polling and diagnostics

Each gateway schedules one Modbus poll at a time. The configured priority interval, 60 seconds by default, applies to total active power and cumulative import/export kWh. Measurements such as voltage, current, power factor, frequency and phase power use the detail interval, 300 seconds by default. The gateway skips missed deadlines and backs off failed meters. The actual cadence depends on the bus and the number of responding meters.

In the gateway's options, select **Change polling intervals** to adjust either interval. **Start fast polling** requests a temporary priority interval for selected meters for a fixed number of minutes. It ends automatically or through **Stop fast polling**. Detail polling continues at its configured interval. The temporary override is cleared if Home Assistant restarts or the gateway reloads.

The **Modbus unit** diagnostic includes `poll_status`, `last_priority_read`, `last_detail_read`, `fast_poll_until` and `fast_poll_interval`. Use the read timestamps to verify freshness even when a measurement remains at the same numeric value. `format_confirmation_required` means an Integer PRO meter identified itself and is waiting for its configured measurement format to be confirmed. `communication_error` means a read failed to reach the unit. Sensor states remain unavailable until valid readings are obtained.

## Pilot checks

Start with one confirmed Unit ID and compare the serial number, voltage, active power and increasing energy counter against a known-good reading. Check that the native device and phase children appear, the configured meter survives a repeat import, and the values recover after a temporary loss of communication. Only add more meters after the shared gateway's response times and polling interval are understood.

Run the offline tests with Python and the workbook libraries declared in the integration manifest.

```sh
python -m unittest discover -s tests -v
```
