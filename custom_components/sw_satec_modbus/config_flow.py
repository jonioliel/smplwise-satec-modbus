"""Configure SATEC gateways and meters in Home Assistant."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from html import escape
import re
from types import MappingProxyType
from typing import Any

import probatio
from modbus_connection import ModbusError

from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryBaseFlow,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryData,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    BooleanSelector,
    FileSelector,
    FileSelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
)
from homeassistant.helpers.translation import async_get_translations

from .config_model import (
    DEFAULT_PORT,
    DETAIL_POLL_INTERVAL_RANGE,
    EXPORT_ENERGY_ENABLED,
    EXPORT_ENERGY_METERS,
    FAST_POLL_DURATION_RANGE,
    FAST_POLL_INTERVAL_RANGE,
    POWER_POLL_INTERVAL_RANGE,
    ConfigurationError,
    ImportCandidate,
    SkippedRow,
    endpoint_key,
    export_energy_options,
    fast_poll_settings,
    gateway_data,
    meter_data,
    plan_import,
    polling_options,
    serial_matches,
    stored_export_energy_options,
    stored_polling_options,
    visible_import_issues,
    workbook_source,
)
from .const import (
    DEFAULT_DETAIL_SCAN_INTERVAL,
    DEFAULT_POWER_SCAN_INTERVAL,
    DOMAIN,
    MODEL_NAMES,
    POWER_ONLY_MODELS,
    SUBENTRY_METER,
)
from .coordinator import (
    POWER_PILOT_DURATION,
    POWER_PILOT_INTERVAL,
    POWER_PILOT_MAX_METERS,
    PowerPilotError,
    async_probe_meter,
)
from .profiles import UnsupportedMeterError
from .workbook import WorkbookImport, WorkbookImportError, parse_workbook


def _number(minimum: int, maximum: int) -> NumberSelector:
    return NumberSelector(
        NumberSelectorConfig(
            min=minimum, max=maximum, step=1, mode=NumberSelectorMode.BOX
        )
    )


_GATEWAY_FIELDS = {
    probatio.Required("name"): TextSelector(),
    probatio.Required("host"): TextSelector(),
    probatio.Required("port", default=DEFAULT_PORT): _number(1, 65535),
}
_POLLING_FIELDS = {
    probatio.Required("power_scan_interval", default=DEFAULT_POWER_SCAN_INTERVAL): _number(
        *POWER_POLL_INTERVAL_RANGE
    ),
    probatio.Required(
        "detail_scan_interval", default=DEFAULT_DETAIL_SCAN_INTERVAL
    ): _number(*DETAIL_POLL_INTERVAL_RANGE),
}
_FAST_POLL_FIELDS = {
    probatio.Required("interval_seconds", default=5): _number(*FAST_POLL_INTERVAL_RANGE),
    probatio.Required("duration_minutes", default=5): _number(*FAST_POLL_DURATION_RANGE),
}
_POLLING_SCHEMA = probatio.Schema(_POLLING_FIELDS)
_SETUP_SCHEMA = probatio.Schema({**_GATEWAY_FIELDS, **_POLLING_FIELDS})
_METER_SCHEMA = probatio.Schema(
    {
        probatio.Required("name"): TextSelector(),
        probatio.Required("profile", default="bfm_ii"): SelectSelector(
            SelectSelectorConfig(
                options=[
                    {"value": key, "label": label} for key, label in MODEL_NAMES.items()
                ]
            )
        ),
        probatio.Required("unit_id"): _number(1, 247),
        probatio.Required("phases", default=3): _number(1, 3),
        probatio.Optional("physical_serial"): TextSelector(),
        probatio.Optional("route"): TextSelector(),
        probatio.Optional("channel"): _number(1, 247),
        probatio.Optional("test_connection", default=False): BooleanSelector(),
    }
)
_WORKBOOK_SCHEMA = probatio.Schema(
    {
        probatio.Required("workbook"): FileSelector(FileSelectorConfig(accept=".xlsx")),
    }
)


def _read_workbook(hass: HomeAssistant, file_id: str) -> WorkbookImport:
    with process_uploaded_file(hass, file_id) as path:
        if path.suffix.casefold() != ".xlsx":
            raise WorkbookImportError("invalid_workbook")
        return parse_workbook(path)


def _units(entry: ConfigEntry, *, exclude: str | None = None) -> set[int]:
    return {
        meter.data["unit_id"]
        for meter in entry.subentries.values()
        if meter.subentry_type == SUBENTRY_METER and meter.subentry_id != exclude
    }


def _as_subentry(data: Mapping[str, Any]) -> ConfigSubentryData:
    return ConfigSubentryData(
        title=data["name"],
        data=data,
        subentry_type=SUBENTRY_METER,
        unique_id=str(data["unit_id"]),
    )


async def _probe_meter(
    hass: HomeAssistant,
    gateway: Mapping[str, Any],
    meter: dict[str, Any],
) -> None:
    try:
        identity = await async_probe_meter(
            hass, gateway["host"], gateway["port"], meter["unit_id"], meter["profile"]
        )
    except UnsupportedMeterError as err:
        raise ConfigurationError("base", "meter_model_mismatch") from err
    except (ModbusError, OSError, ValueError, HomeAssistantError) as err:
        raise ConfigurationError("base", "cannot_connect") from err

    expected = meter["physical_serial"]
    if expected and not serial_matches(expected, identity.serial_number):
        raise ConfigurationError("base", "serial_mismatch")
    meter["physical_serial"] = expected or str(identity.serial_number)


def _preview_text(value: str) -> str:
    """Escape workbook text before it is displayed in Markdown placeholders."""
    line = " ".join(value.split())[:200]
    return re.sub(r"([\\`*_\[\]()#~])", r"\\\1", escape(line, quote=False))


def _skips_text(items: list[SkippedRow], translations: Mapping[str, str]) -> str:
    lines = []
    for item in items:
        parts = []
        if item.name:
            parts.append(_preview_text(item.name))
        if item.unit_id is not None:
            parts.append(f"ID {_preview_text(str(item.unit_id))}")
        parts.extend((_preview_text(item.sheet), str(item.row)))
        if item.detail:
            parts.append(_preview_text(item.detail))
        parts.append(
            ", ".join(
                translations.get(
                    f"component.{DOMAIN}.common.import_reason_{reason}",
                    reason.replace("_", " "),
                )
                for reason in item.reasons
            )
        )
        lines.append("- " + " · ".join(parts))
    return "\n".join(lines)


def _candidate_label(candidate: ImportCandidate) -> str:
    row = candidate.row
    parts = [f"{row.unit_id} · {row.name}", MODEL_NAMES[candidate.data["profile"]]]
    if row.route:
        parts.append(row.route)
    if "unverified" in row.review:
        parts.append("⚠")
    return " · ".join(parts)


class _WorkbookFlow(ConfigEntryBaseFlow):
    """Shared upload, endpoint mapping and preview for new and existing gateways."""

    _workbook: WorkbookImport
    _sources: Counter[str]
    _source: str
    _target_key: str

    def _gateway(self) -> Mapping[str, Any]:
        raise NotImplementedError

    def _existing_units(self) -> set[int]:
        return set()

    @callback
    def _finish_import(self, selected: list[dict[str, Any]]) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_upload(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Read the workbook once and discover its connection groups."""
        errors = {}
        if user_input is not None:
            try:
                self._workbook = await self.hass.async_add_executor_job(
                    _read_workbook, self.hass, user_input["workbook"]
                )
            except WorkbookImportError as err:
                errors["base"] = (
                    "workbook_too_large" if str(err) == "workbook_too_large" else "invalid_workbook"
                )
            except (OSError, ValueError):
                errors["base"] = "invalid_workbook"
            else:
                self._target_key = endpoint_key(self._gateway())
                self._sources = Counter(
                    workbook_source(row.endpoint) for row in self._workbook.meters
                )
                if not self._sources:
                    self._source = ""
                    return await self.async_step_preview()
                if set(self._sources) == {self._gateway()["host"]}:
                    self._source = self._gateway()["host"]
                    return await self.async_step_preview()
                return await self.async_step_source()

        return self.async_show_form(
            step_id="upload", data_schema=_WORKBOOK_SCHEMA, errors=errors
        )

    async def async_step_source(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Explicitly map one workbook endpoint to the current gateway."""
        sources = tuple(sorted(self._sources))
        if user_input is not None:
            self._source = sources[int(user_input["source"])]
            return await self.async_step_preview()

        host = self._gateway()["host"]
        default = str(sources.index(host)) if host in sources else None
        options = [
            {
                "value": str(index),
                "label": f"{source or '—'} ({self._sources[source]})",
            }
            for index, source in enumerate(sources)
        ]
        field = (
            probatio.Required("source", default=default)
            if default is not None
            else probatio.Required("source")
        )
        return self.async_show_form(
            step_id="source",
            data_schema=probatio.Schema(
                {field: SelectSelector(SelectSelectorConfig(options=options))}
            ),
            description_placeholders={"target": _preview_text(self._target_key)},
        )

    async def async_step_preview(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show import decisions and save only the selected eligible rows."""
        if self._target_key != endpoint_key(self._gateway()):
            return self.async_abort(reason="import_changed")
        candidates, skipped = plan_import(
            self._workbook.meters, self._source, self._existing_units()
        )
        listed = {
            (item.sheet, item.row, reason)
            for item in skipped
            for reason in item.reasons
        }
        skipped += [
            SkippedRow(
                issue.source_sheet,
                issue.source_row,
                (issue.code,),
                issue.detail,
                issue.name,
                issue.unit_id,
            )
            for issue in self._workbook.issues
            if (issue.source_sheet, issue.source_row, issue.code) not in listed
        ]
        shown = visible_import_issues(skipped)
        errors = {}
        if user_input is not None:
            chosen = user_input.get("meters", [])
            if any(key not in candidates for key in chosen):
                errors["base"] = "import_changed"
            else:
                selected = [dict(candidates[key].data) for key in dict.fromkeys(chosen)]
                if selected and user_input.get("test_connection"):
                    try:
                        await _probe_meter(self.hass, self._gateway(), selected[0])
                    except ConfigurationError as err:
                        errors[err.field] = err.code
                if not errors:
                    if self._target_key != endpoint_key(self._gateway()):
                        return self.async_abort(reason="import_changed")
                    return self._finish_import(selected)

        schema = {}
        if candidates:
            defaults = [
                key
                for key, candidate in candidates.items()
                if "unverified" not in candidate.row.review
            ]
            schema = {
                probatio.Required("meters", default=defaults): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            {"value": key, "label": _candidate_label(candidate)}
                            for key, candidate in candidates.items()
                        ],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                probatio.Optional("test_connection", default=False): BooleanSelector(),
            }
            if user_input is not None:
                user_input = {
                    **user_input,
                    "meters": [key for key in chosen if key in candidates],
                }

        translations = (
            await async_get_translations(
                self.hass, self.hass.config.language, "common", {DOMAIN}
            )
            if shown
            else {}
        )
        return self.async_show_form(
            step_id="preview",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), user_input
            ),
            errors=errors,
            last_step=True,
            description_placeholders={
                "source": _preview_text(self._source) or "—",
                "target": _preview_text(endpoint_key(self._gateway())),
                "eligible": str(len(candidates)),
                "skipped": str(len(skipped)),
                "shown": str(len(shown)),
                "other_endpoints": str(
                    sum(
                        count
                        for source, count in self._sources.items()
                        if source != self._source
                    )
                ),
                "details": _skips_text(shown, translations),
            },
        )


class SatecConfigFlow(_WorkbookFlow, ConfigFlow, domain=DOMAIN):
    """Create or reconfigure one SATEC gateway."""

    _gateway_title: str
    _gateway_data: dict[str, Any]
    _polling_options: dict[str, int]

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {SUBENTRY_METER: MeterSubentryFlow}

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return SatecOptionsFlow()

    def _gateway(self) -> Mapping[str, Any]:
        return self._gateway_data

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Collect the network endpoint and normal polling intervals."""
        errors = {}
        if user_input is not None:
            try:
                title, data = gateway_data(user_input)
                options = polling_options(user_input)
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                await self.async_set_unique_id(endpoint_key(data))
                self._abort_if_unique_id_configured()
                self._gateway_title = title
                self._gateway_data = data
                self._polling_options = options
                return await self.async_step_add_meters()

        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                _SETUP_SCHEMA, user_input
            ),
            errors=errors,
        )

    async def async_step_add_meters(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose manual setup, Excel import, or setup with no initial meters."""
        return self.async_show_menu(
            step_id="add_meters", menu_options=["manual", "upload", "finish"]
        )

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the first meter manually."""
        errors = {}
        if user_input is not None:
            try:
                data = meter_data(user_input)
                if user_input.get("test_connection"):
                    await _probe_meter(self.hass, self._gateway_data, data)
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                return self._finish_import([data])

        return self.async_show_form(
            step_id="manual",
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, user_input),
            errors=errors,
            last_step=True,
        )

    async def async_step_finish(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add the gateway with no initial meters."""
        return self._finish_import([])

    @callback
    def _finish_import(self, selected: list[dict[str, Any]]) -> ConfigFlowResult:
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=self._gateway_title,
            data=self._gateway_data,
            options=self._polling_options,
            subentries=[_as_subentry(meter) for meter in selected],
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the connection without recreating meter devices."""
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            try:
                title, data = gateway_data(user_input)
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                self._async_abort_entries_match(data)
                return self.async_update_and_abort(
                    entry, title=title, data=data, unique_id=endpoint_key(data)
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(_GATEWAY_FIELDS),
                user_input
                if user_input is not None
                else {**entry.data, "name": entry.title},
            ),
            errors=errors,
            last_step=True,
        )


class MeterSubentryFlow(ConfigSubentryFlow):
    """Add or edit a manually configured meter on an existing gateway."""

    async def _edit_meter(
        self, step: str, user_input: dict[str, Any] | None
    ) -> SubentryFlowResult:
        entry = self._get_entry()
        meter = self._get_reconfigure_subentry() if step == "reconfigure" else None
        meter_id = meter.subentry_id if meter is not None else None
        errors = {}
        if user_input is not None:
            try:
                data = meter_data(user_input)
                if data["unit_id"] in _units(entry, exclude=meter_id):
                    raise ConfigurationError("unit_id", "duplicate_unit_id")
                if user_input.get("test_connection"):
                    await _probe_meter(self.hass, entry.data, data)
                    if data["unit_id"] in _units(entry, exclude=meter_id):
                        raise ConfigurationError("unit_id", "duplicate_unit_id")
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                unique_id = str(data["unit_id"])
                if meter is None:
                    return self.async_create_entry(
                        title=data["name"], data=data, unique_id=unique_id
                    )
                return self.async_update_and_abort(
                    entry, meter, title=data["name"], data=data, unique_id=unique_id
                )

        suggested = user_input if user_input is not None else (meter.data if meter else {})
        return self.async_show_form(
            step_id=step,
            data_schema=self.add_suggested_values_to_schema(_METER_SCHEMA, suggested),
            errors=errors,
            last_step=True,
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._edit_meter("user", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        return await self._edit_meter("reconfigure", user_input)


class SatecOptionsFlow(_WorkbookFlow, OptionsFlow):
    """Import workbook rows and configure polling and returned energy."""

    def _gateway(self) -> Mapping[str, Any]:
        return self.config_entry.data

    def _existing_units(self) -> set[int]:
        return _units(self.config_entry)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "upload",
                "polling",
                "export_energy",
                "start_power_pilot",
                "start_fast_poll",
                "stop_fast_poll",
            ],
        )

    async def async_step_polling(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors = {}
        current_options = stored_polling_options(self.config_entry.options)
        if user_input is not None:
            try:
                options = polling_options({**current_options, **user_input})
            except ConfigurationError as err:
                errors[err.field] = err.code
            else:
                updated_options = {**self.config_entry.options, **options}
                updated_options.pop("scan_interval", None)
                return self.async_create_entry(title="", data=updated_options)
        return self.async_show_form(
            step_id="polling",
            data_schema=self.add_suggested_values_to_schema(
                _POLLING_SCHEMA,
                user_input if user_input is not None else current_options,
            ),
            errors=errors,
            last_step=True,
        )

    async def async_step_export_energy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure returned energy for all meters or selected ones."""
        entry = self.config_entry
        meters = sorted(
            (
                meter
                for meter in entry.subentries.values()
                if meter.subentry_type == SUBENTRY_METER
                and (profile := meter.data.get("profile")) in MODEL_NAMES
                and profile not in POWER_ONLY_MODELS
            ),
            key=lambda meter: meter.data["unit_id"],
        )
        meter_ids = {meter.subentry_id for meter in meters}
        errors = {}
        if user_input is not None:
            try:
                options = export_energy_options(user_input, meter_ids)
            except ConfigurationError as err:
                field = err.field
                if field == EXPORT_ENERGY_METERS and not meters:
                    field = "base"
                errors[field] = err.code
            else:
                return self.async_create_entry(
                    title="", data={**entry.options, **options}
                )

        schema = {
            probatio.Required(EXPORT_ENERGY_ENABLED, default=True): BooleanSelector()
        }
        if meters:
            schema[probatio.Optional(EXPORT_ENERGY_METERS, default=[])] = SelectSelector(
                SelectSelectorConfig(
                    options=[
                        {
                            "value": meter.subentry_id,
                            "label": f"{meter.data['unit_id']} · {meter.title}",
                        }
                        for meter in meters
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        return self.async_show_form(
            step_id="export_energy",
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema),
                stored_export_energy_options(
                    entry.options if user_input is None else user_input, meter_ids
                ),
            ),
            errors=errors,
            last_step=True,
        )

    async def async_step_start_power_pilot(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Run the bounded total active power pilot on selected meters."""
        return self._fast_poll_form("start_power_pilot", user_input)

    async def async_step_start_fast_poll(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Start or replace temporary total active power polling for selected meters."""
        return self._fast_poll_form("start_fast_poll", user_input)

    async def async_step_stop_fast_poll(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Restore normal polling for selected meters."""
        return self._fast_poll_form("stop_fast_poll", user_input)

    @callback
    def _fast_poll_form(
        self, step_id: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        entry = self.config_entry
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="gateway_not_loaded")

        runtime = entry.runtime_data
        loaded_ids = {meter.subentry.subentry_id for meter in runtime.meters}
        meters = {
            meter.subentry_id: meter
            for meter in entry.subentries.values()
            if meter.subentry_id in loaded_ids
        }
        if not meters:
            return self.async_abort(reason="no_meters")

        starting = step_id == "start_fast_poll"
        piloting = step_id == "start_power_pilot"
        pilot_details = (
            {
                "interval_seconds": str(POWER_PILOT_INTERVAL),
                "duration_minutes": str(POWER_PILOT_DURATION // 60),
                "max_meters": str(POWER_PILOT_MAX_METERS),
            }
            if piloting
            else None
        )
        errors = {}
        if user_input is not None:
            selected = set(user_input["meters"])
            if not selected:
                errors["meters"] = "no_meters_selected"
            elif not selected <= meters.keys():
                errors["meters"] = "meter_selection_changed"
            elif piloting:
                try:
                    runtime.start_power_pilot(selected)
                except PowerPilotError as err:
                    errors["base"] = err.code
                else:
                    return self.async_abort(
                        reason="power_pilot_started",
                        description_placeholders=pilot_details,
                    )
            elif starting:
                try:
                    interval, duration = fast_poll_settings(user_input)
                    runtime.start_fast_poll(selected, interval, duration)
                except ConfigurationError as err:
                    errors[err.field] = err.code
                except PowerPilotError as err:
                    errors["base"] = err.code
                else:
                    return self.async_abort(
                        reason="fast_poll_started",
                        description_placeholders={
                            "interval_seconds": str(interval),
                            "duration_minutes": str(duration // 60),
                        },
                    )
            else:
                runtime.stop_fast_poll(selected)
                return self.async_abort(reason="fast_poll_stopped")

        visible_ids = (
            meters.keys() if starting or piloting else runtime.fast_poll_subentry_ids
        )
        visible_meters = sorted(
            (meter for meter_id, meter in meters.items() if meter_id in visible_ids),
            key=lambda meter: meter.data["unit_id"],
        )
        if not visible_meters:
            return self.async_abort(reason="no_fast_polling_meters")

        schema = {
            probatio.Required("meters"): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        {
                            "value": meter.subentry_id,
                            "label": f"{meter.data['unit_id']} · {meter.title}",
                        }
                        for meter in visible_meters
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            ),
        }
        if starting:
            schema.update(_FAST_POLL_FIELDS)
        if user_input is not None:
            user_input = {
                **user_input,
                "meters": [
                    meter_id for meter_id in user_input["meters"] if meter_id in visible_ids
                ],
            }

        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                probatio.Schema(schema), user_input
            ),
            errors=errors,
            description_placeholders=pilot_details,
            last_step=True,
        )

    @callback
    def _finish_import(self, selected: list[dict[str, Any]]) -> ConfigFlowResult:
        entry = self.config_entry
        existing = _units(entry)
        if existing.intersection(meter["unit_id"] for meter in selected):
            return self.async_abort(reason="import_changed")

        for meter in selected:
            self.hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    title=meter["name"],
                    data=MappingProxyType(meter),
                    subentry_type=SUBENTRY_METER,
                    unique_id=str(meter["unit_id"]),
                ),
            )
        return self.async_create_entry(title="", data=dict(entry.options))
