# SW SATEC Modbus

SW SATEC Modbus reads electricity meters through Modbus TCP and exposes each logical meter as a separate Home Assistant device. Devices with multiple phases have a child device for each configured phase. Home Assistant manages the connection and its request queue.

## Pilot profiles

| Meter | Measurements |
| --- | --- |
| SATEC BFM II | Meter-level and per-phase electrical measurements, plus meter-level import and export kWh |
| SATEC BFM136 | Meter-level and per-phase electrical measurements, plus meter-level import and export kWh |
| SATEC PM135EH-5 | Meter-level and per-phase electrical measurements, plus meter-level import and export kWh. Optional phase import kWh when enabled in the meter |

All measurement values use the manufacturer's 32-bit register maps. PM135 decoding follows the meter's configured integer or IEEE 754 format. The integration uses Modbus reads only. The initial release targets translated or native Modbus TCP. Other SATEC model rows and thermal meter rows appear in the Excel preview while awaiting a verified profile.

## Installation

Use Home Assistant Core 2026.11 or later. Go to **Settings → Marketplace → Add from link**, enter `https://github.com/jonioliel/smplwise-satec-modbus` and install **SW SATEC Modbus**. The repository root contains the Marketplace metadata.

Open **Settings → Devices & services → Add integration → SW SATEC Modbus**. Enter the gateway hostname or address and its TCP port. Then add a meter manually, upload a supported XLSX workbook, or finish and add meters later from the gateway entry.

Excel import shows eligible and skipped rows before saving. It imports the selected source endpoint and retains the existing meter for a Unit ID that has already been added. Use the meter's reconfigure action to edit that meter. If the diagnostic reports a serial mismatch, confirm the physical mapping and correct the meter settings. Its measurement entities stay unavailable while the serial numbers differ.

## Pilot checks

Start with one confirmed Unit ID and compare the serial number, voltage, active power and increasing energy counter against a known-good reading. Check that the native device and phase children appear, the configured meter survives a repeat import, and the values recover after a temporary loss of communication. Only add more meters after the shared gateway's response times and polling interval are understood.

Run the offline tests with Python and the workbook libraries declared in the integration manifest.

```sh
python -m unittest discover -s tests -v
```
