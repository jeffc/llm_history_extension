"""LLM History and Entity ID Extension integration."""

from datetime import datetime, timedelta
from decimal import Decimal
from enum import Enum
from functools import partial
import logging
import re
from typing import Any
import voluptuous as vol

from homeassistant.components.homeassistant import async_should_expose
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, llm
from homeassistant.util import dt as dt_util, yaml as yaml_util

_LOGGER = logging.getLogger(__name__)

DOMAIN = "llm_history_extension"

_ENTITY_ID_RE = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
_WINDOW_RE = re.compile(r"^(all|\d+(s|m|h|d|w|mo|y))$")
_AGGREGATIONS = ("raw", "mean", "min", "max", "sum", "count", "first", "last")
_NUMERIC_AGGREGATIONS = {"mean", "min", "max", "sum"}
_MAX_RAW_ENTRIES = 250
_RECORDER_RETENTION_CUTOFF = timedelta(days=28)


def _ensure_utc(dt: datetime) -> datetime:
    """Normalize a datetime (aware or naive) to UTC."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return dt_util.as_utc(dt)


def _auto_window_for_span(span: timedelta) -> str:
    """Pick a sensible Flux aggregateWindow duration for a time span."""
    if span <= timedelta(days=2):
        return "15m"
    if span <= timedelta(days=7):
        return "1h"
    if span <= timedelta(days=30):
        return "6h"
    if span <= timedelta(days=180):
        return "1d"
    return "1w"


def _format_value(val: Any) -> Any:
    """Format a Flux record value cleanly for LLM consumption."""
    if isinstance(val, float):
        rounded = round(val, 3)
        return int(rounded) if rounded.is_integer() else rounded
    return val


def _get_influxdb_config(hass: HomeAssistant) -> dict[str, Any] | None:
    """Retrieve the active InfluxDB v2 config entry data, if configured and loaded."""
    if "influxdb" not in hass.config.components:
        return None
    for entry in hass.config_entries.async_entries("influxdb"):
        if entry.disabled_by is None and str(entry.data.get("api_version")) == "2":
            return dict(entry.data)
    return None


def _query_influxdb_sync(
    cfg: dict[str, Any],
    entity_ids: list[str],
    start_utc: datetime,
    end_utc: datetime,
    aggregation: str,
    window: str | None,
    unit_map: dict[str, str | None],
) -> dict[str, Any]:
    """Query long-term history from InfluxDB v2 (runs in executor)."""
    from influxdb_client import InfluxDBClient  # noqa: PLC0415

    bucket = cfg["bucket"]
    start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    stop_iso = end_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    span = end_utc - start_utc
    local_range_label = (
        f"{dt_util.as_local(start_utc).strftime('%Y-%m-%d %H:%M:%S')} to "
        f"{dt_util.as_local(end_utc).strftime('%Y-%m-%d %H:%M:%S')}"
    )

    result_dict: dict[str, Any] = {}
    notes: list[str] = []

    with InfluxDBClient(
        url=cfg["url"],
        token=cfg["token"],
        org=cfg["organization"],
        verify_ssl=cfg.get("verify_ssl", True),
        ssl_ca_cert=cfg.get("ssl_ca_cert"),
        timeout=30000,
    ) as client:
        query_api = client.query_api()

        for entity_id in entity_ids:
            if not _ENTITY_ID_RE.match(entity_id):
                result_dict[entity_id] = {"error": f"Invalid entity_id format: {entity_id}"}
                continue

            domain, ent_name = entity_id.split(".", 1)
            unit = unit_map.get(entity_id)

            # Determine which _field ("state" vs "value") exists for this entity.
            probe_flux = (
                f'from(bucket: "{bucket}")\n'
                f"  |> range(start: {start_iso}, stop: {stop_iso})\n"
                f'  |> filter(fn: (r) => r.domain == "{domain}" and r.entity_id == "{ent_name}")\n'
                f'  |> filter(fn: (r) => r._field == "state" or r._field == "value")\n'
                f"  |> last()"
            )
            probe_tables = query_api.query(probe_flux)
            available_fields = {
                rec.get_field() for tbl in probe_tables for rec in tbl.records
            }
            if not available_fields:
                continue

            if aggregation in _NUMERIC_AGGREGATIONS:
                if "value" not in available_fields:
                    notes.append(
                        f"{entity_id}: no numeric 'value' field available for '{aggregation}'."
                    )
                    continue
                target_field = "value"
            else:
                target_field = "state" if "state" in available_fields else "value"

            base_flux = (
                f'from(bucket: "{bucket}")\n'
                f"  |> range(start: {start_iso}, stop: {stop_iso})\n"
                f'  |> filter(fn: (r) => r.domain == "{domain}" and r.entity_id == "{ent_name}")\n'
                f'  |> filter(fn: (r) => r._field == "{target_field}")\n'
                f'  |> group(columns: ["domain", "entity_id", "_field"])'
            )

            eff_agg = aggregation
            eff_window = window
            if eff_agg == "raw" and target_field == "value" and span > timedelta(days=2):
                eff_agg = "mean"
                eff_window = eff_window or _auto_window_for_span(span)
                notes.append(
                    f"{entity_id}: auto-downsampled to {eff_window} mean over long range; "
                    "specify aggregation/window to customize."
                )

            if eff_agg != "raw":
                eff_window = eff_window or _auto_window_for_span(span)
                if eff_window == "all":
                    flux = f"{base_flux}\n  |> {eff_agg}()"
                else:
                    flux = (
                        f"{base_flux}\n"
                        f'  |> aggregateWindow(every: {eff_window}, fn: {eff_agg}, timeSrc: "_start", createEmpty: false)\n'
                        f'  |> keep(columns: ["_time", "_value"])\n'
                        f'  |> sort(columns: ["_time"])'
                    )
            else:
                flux = (
                    f"{base_flux}\n"
                    f'  |> keep(columns: ["_time", "_value"])\n'
                    f'  |> sort(columns: ["_time"])'
                )

            tables = query_api.query(flux)
            raw_rows: list[tuple[datetime | None, Any]] = [
                (rec.get_time(), rec.get_value())
                for tbl in tables
                for rec in tbl.records
            ]
            if not raw_rows:
                continue

            if eff_agg == "raw" and target_field == "state":
                deduped: list[tuple[datetime | None, Any]] = []
                for ts, val in raw_rows:
                    if not deduped or deduped[-1][1] != val:
                        deduped.append((ts, val))
                raw_rows = deduped

            if eff_agg == "raw" and len(raw_rows) > _MAX_RAW_ENTRIES:
                total = len(raw_rows)
                if target_field == "state":
                    raw_rows = raw_rows[-_MAX_RAW_ENTRIES:]
                    notes.append(
                        f"{entity_id}: showing most recent {_MAX_RAW_ENTRIES} of {total} state changes."
                    )
                else:
                    step = max(1, total // _MAX_RAW_ENTRIES)
                    raw_rows = raw_rows[::step][:_MAX_RAW_ENTRIES]
                    notes.append(
                        f"{entity_id}: sampled {len(raw_rows)} of {total} raw points."
                    )

            entity_history: list[dict[str, Any]] = []
            for ts, val in raw_rows:
                ts_str = (
                    dt_util.as_local(ts).strftime("%Y-%m-%d %H:%M:%S")
                    if ts is not None
                    else local_range_label
                )
                entry: dict[str, Any] = {
                    "timestamp": ts_str,
                    "state": _format_value(val),
                }
                if unit:
                    entry["unit_of_measurement"] = unit
                entity_history.append(entry)

            result_dict[entity_id] = entity_history

    return {"data": result_dict, "notes": notes}


_DEFAULT_INTERESTING_ATTRIBUTES = {
    "temperature",
    "current_temperature",
    "temperature_unit",
    "brightness",
    "humidity",
    "unit_of_measurement",
    "device_class",
    "current_position",
    "percentage",
    "volume_level",
    "media_title",
    "media_artist",
    "media_album_name",
}


class CustomGetHistoryTool(llm.Tool):
    """Custom history tool injected into Assist API."""

    name = "GetHistory"
    description = (
        "Retrieves the state history for one or more entities over a specified period. "
        "Supports both recent history (last 30 days) and long-term history (months or years ago via InfluxDB). "
        "Returns state changes or aggregated values with human-readable timestamps in the local timezone. "
        "Pass optional `attributes` (or `['*']`) to include custom state attributes in recent history results."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "entity_ids",
                description="The entity ID or list of entity IDs to query the history for.",
            ): vol.All(cv.ensure_list, [cv.string]),
            vol.Optional(
                "start_time",
                description="The start time of the history query in ISO 8601 format (e.g. 2026-06-18T20:00:00Z). Defaults to 24 hours ago.",
            ): cv.datetime,
            vol.Optional(
                "end_time",
                description="The end time of the history query in ISO 8601 format (e.g. 2026-06-18T21:00:00Z). Defaults to now.",
            ): cv.datetime,
            vol.Optional(
                "aggregation",
                description=(
                    "Optional aggregation function for numeric or long-term queries: "
                    "'raw', 'mean', 'min', 'max', 'sum', 'count', 'first', or 'last'."
                ),
            ): vol.In(_AGGREGATIONS),
            vol.Optional(
                "window",
                description=(
                    "Optional time window when using aggregation (e.g. '15m', '1h', '6h', '1d', '1w', '1mo', "
                    "or 'all' for a single summary over the entire period)."
                ),
            ): cv.string,
            vol.Optional(
                "attributes",
                description=(
                    "Optional attribute name or list of attribute names to include for each historical state "
                    "in recent (Recorder) history queries. Use ['*'] to include all attributes."
                ),
            ): vol.All(cv.ensure_list, [cv.string]),
        }
    )

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> dict[str, Any]:
        """Call the tool."""
        args = self.parameters(tool_input.tool_args)
        entity_ids = args["entity_ids"]
        aggregation = args.get("aggregation") or "raw"
        window = args.get("window")
        if window is not None:
            window = window.strip().lower()
            if not _WINDOW_RE.match(window):
                return {
                    "success": False,
                    "error": f"Invalid window '{window}'. Use e.g. '15m', '1h', '6h', '1d', '1w', '1mo', or 'all'.",
                }

        if llm_context.assistant is None:
            return {"success": False, "error": "No assistant configured"}

        for entity_id in entity_ids:
            if not async_should_expose(hass, llm_context.assistant, entity_id):
                return {"success": False, "error": f"Entity {entity_id} is not exposed to the LLM assistant"}

        now_utc = dt_util.utcnow()
        end_time = _ensure_utc(args["end_time"]) if args.get("end_time") else now_utc
        start_time = (
            _ensure_utc(args["start_time"])
            if args.get("start_time")
            else (end_time - timedelta(days=1))
        )
        if start_time >= end_time:
            return {"success": False, "error": "start_time must be before end_time"}

        use_influx = (
            aggregation != "raw"
            or window is not None
            or start_time < (now_utc - _RECORDER_RETENTION_CUTOFF)
        )

        if not use_influx:
            recorder_instance = None
            history_mod = None
            try:
                from homeassistant.components.recorder import get_instance, history as history_mod  # noqa: PLC0415

                recorder_instance = get_instance(hass)
            except (ImportError, KeyError):
                recorder_instance = None

            if recorder_instance is not None and history_mod is not None:
                try:
                    historical_states = await recorder_instance.async_add_executor_job(
                        partial(
                            history_mod.get_significant_states,
                            hass,
                            start_time,
                            end_time,
                            entity_ids=entity_ids,
                            include_start_time_state=True,
                            significant_changes_only=False,
                            minimal_response=False,
                        )
                    )
                except Exception as err:
                    return {"success": False, "error": f"Failed to retrieve history: {err}"}

                requested_attributes = args.get("attributes")
                if requested_attributes is None:
                    include_all_attrs = False
                    interesting_attributes = _DEFAULT_INTERESTING_ATTRIBUTES
                elif "*" in requested_attributes:
                    include_all_attrs = True
                    interesting_attributes = set()
                else:
                    include_all_attrs = False
                    interesting_attributes = {
                        a.strip() for a in requested_attributes if a and a.strip()
                    }

                result_dict = {}
                for entity_id, states in historical_states.items():
                    entity_history = []
                    for state in states:
                        entry = {
                            "timestamp": dt_util.as_local(state.last_updated).strftime("%Y-%m-%d %H:%M:%S"),
                            "state": state.state,
                        }
                        if include_all_attrs:
                            for attr, val in state.attributes.items():
                                entry[attr] = (
                                    str(val) if isinstance(val, (Enum, Decimal, int)) else val
                                )
                        else:
                            for attr in interesting_attributes:
                                if attr in state.attributes:
                                    val = state.attributes[attr]
                                    entry[attr] = (
                                        str(val) if isinstance(val, (Enum, Decimal, int)) else val
                                    )
                        entity_history.append(entry)
                    result_dict[entity_id] = entity_history

                if result_dict:
                    return {
                        "success": True,
                        "result": yaml_util.dump(result_dict),
                    }
                # Fall back to InfluxDB if recorder had no rows for the requested entities.

        influx_cfg = _get_influxdb_config(hass)
        if influx_cfg is None:
            if use_influx:
                return {
                    "success": False,
                    "error": "InfluxDB v2 integration is not enabled for long-term or aggregated history queries.",
                }
            return {
                "success": True,
                "result": "No history found for the requested entities in the specified period.",
            }

        unit_map: dict[str, str | None] = {}
        for entity_id in entity_ids:
            st = hass.states.get(entity_id)
            unit_map[entity_id] = st.attributes.get("unit_of_measurement") if st else None

        try:
            influx_res = await hass.async_add_executor_job(
                _query_influxdb_sync,
                influx_cfg,
                entity_ids,
                start_time,
                end_time,
                aggregation,
                window,
                unit_map,
            )
        except ImportError:
            _LOGGER.warning("InfluxDB query skipped: 'influxdb_client' package is not installed")
            return {
                "success": False,
                "error": "InfluxDB client library ('influxdb_client') is not installed.",
            }
        except Exception as err:
            _LOGGER.exception("Failed to query InfluxDB history: %s", err)
            return {"success": False, "error": f"Failed to retrieve InfluxDB history: {err}"}

        data = influx_res["data"]
        notes = influx_res["notes"]
        if not data:
            return {
                "success": True,
                "result": "No history found for the requested entities in the specified period.",
            }

        payload: dict[str, Any] = {"source": "influxdb", "history": data}
        if notes:
            payload["notes"] = notes

        return {
            "success": True,
            "result": yaml_util.dump(payload),
        }


_PATCHED = False


def _apply_patches(hass: HomeAssistant) -> None:
    """Apply dynamic patches for LLM History and Entity ID Extension.
    
    This function detects whether we are running on a legacy version of Home Assistant
    (pre-2026.8) or a newer version (2026.8+). It dynamically hot-patches the respective
    LLM classes/functions in memory to inject 'entity_id' into exposed entities and register
    the `CustomGetHistoryTool` tool.
    """
    global _PATCHED
    if _PATCHED:
        return

    _LOGGER.info("Applying dynamic patches for LLM History and Entity ID Extension")

    # Check if the legacy internal function _get_exposed_entities exists in homeassistant.helpers.llm.
    if hasattr(llm, "_get_exposed_entities"):
        _LOGGER.info("Detected pre-2026.8 Home Assistant LLM architecture; applying legacy patches")
        
        # 1. Legacy Patch: Overwrite entity list serialization to include entity_id.
        original_get_exposed_entities = llm._get_exposed_entities

        @callback
        def custom_get_exposed_entities(hass: HomeAssistant, assistant: str, include_state: bool = True):
            """Custom wrapper that appends 'entity_id' to serialized entities, scripts, and calendars."""
            data = original_get_exposed_entities(hass, assistant, include_state)
            if "entities" in data:
                for entity_id, info in data["entities"].items():
                    info["entity_id"] = entity_id
            if "script" in data:
                for script_id, info in data["script"].items():
                    info["entity_id"] = script_id
            if "calendar" in data:
                for calendar_id, info in data["calendar"].items():
                    info["entity_id"] = calendar_id
            return data

        llm._get_exposed_entities = custom_get_exposed_entities

        # 2. Legacy Patch: Intercept AssistAPI._async_get_tools to append the CustomGetHistoryTool.
        if hasattr(llm, "AssistAPI") and hasattr(llm.AssistAPI, "_async_get_tools"):
            original_get_tools = llm.AssistAPI._async_get_tools

            @callback
            def custom_get_tools(self, llm_context: llm.LLMContext, exposed_entities: dict | None) -> list[llm.Tool]:
                """Custom wrapper that appends CustomGetHistoryTool if exposed entities are present."""
                tools = original_get_tools(self, llm_context, exposed_entities)
                if exposed_entities and exposed_entities.get("entities"):
                    tools.append(CustomGetHistoryTool())
                return tools

            llm.AssistAPI._async_get_tools = custom_get_tools
    else:
        _LOGGER.info("Detected 2026.8+ Home Assistant LLM architecture; applying new patches")

        # 1. Modern Patch: Patch homeassistant.components.homeassistant.llm.async_get_exposed_entities
        # in order to inject the 'entity_id' into each entity's serialized info dictionary.
        try:
            import homeassistant.components.homeassistant.llm as ha_llm
            if hasattr(ha_llm, "async_get_exposed_entities"):
                original_async_get_exposed_entities = ha_llm.async_get_exposed_entities

                @callback
                def custom_async_get_exposed_entities(
                    hass: HomeAssistant,
                    assistant: str,
                    include_state: bool = True,
                ) -> dict[str, dict[str, Any]]:
                    """Wrapper to retrieve exposed entities and inject 'entity_id' directly into their attributes."""
                    entities = original_async_get_exposed_entities(hass, assistant, include_state)
                    for entity_id, info in entities.items():
                        info["entity_id"] = entity_id
                    return entities

                ha_llm.async_get_exposed_entities = custom_async_get_exposed_entities
                _LOGGER.info("Successfully patched ha_llm.async_get_exposed_entities")
            else:
                _LOGGER.warning("ha_llm.async_get_exposed_entities not found to patch")
        except ImportError:
            _LOGGER.warning("homeassistant.components.homeassistant.llm not available; skipping entity_id patch")
        except Exception as err:
            _LOGGER.exception("Failed to patch async_get_exposed_entities: %s", err)

        # 2. Modern Patch: Patch AssistAPI.async_get_api_instance in homeassistant.components.llm
        # to inject the CustomGetHistoryTool into the retrieved APIInstance tools list.
        try:
            import homeassistant.components.llm as llm_comp
            if hasattr(llm_comp, "AssistAPI") and hasattr(llm_comp.AssistAPI, "async_get_api_instance"):
                original_async_get_api_instance = llm_comp.AssistAPI.async_get_api_instance

                async def custom_async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
                    """Wrapper that intercepts API instance retrieval and registers CustomGetHistoryTool if entities are exposed."""
                    api_instance = await original_async_get_api_instance(self, llm_context)
                    if self.id == llm.LLM_API_ASSIST:
                        try:
                            from homeassistant.components.homeassistant.llm import async_get_exposed_entities
                            exposed_entities = async_get_exposed_entities(self.hass, llm_context.assistant)
                        except (ImportError, AttributeError):
                            exposed_entities = None

                        if exposed_entities:
                            # Avoid appending duplicate tool instances to the same API instance.
                            if not any(isinstance(t, CustomGetHistoryTool) for t in api_instance.tools):
                                api_instance.tools.append(CustomGetHistoryTool())
                    return api_instance

                llm_comp.AssistAPI.async_get_api_instance = custom_async_get_api_instance
                _LOGGER.info("Successfully patched llm_comp.AssistAPI.async_get_api_instance")
            else:
                _LOGGER.warning("llm_comp.AssistAPI.async_get_api_instance not found to patch")
        except ImportError:
            _LOGGER.warning("homeassistant.components.llm not available; skipping AssistAPI patch")
        except Exception as err:
            _LOGGER.exception("Failed to patch AssistAPI.async_get_api_instance: %s", err)
    _PATCHED = True


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the LLM extension integration and apply patches."""
    _apply_patches(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up LLM History & Entity ID Extension from a config entry."""
    _apply_patches(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return True
