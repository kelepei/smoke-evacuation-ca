"""D-side adapter from B runtimes to the shared snapshot shape.

This module deliberately uses structural (duck-typed) reads so the
visualization layer does not modify or depend on concrete A/B/C classes. B's
current public ``EvacEngine`` fields are preferred; old private state is only
a compatibility fallback.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import Enum
import math
from numbers import Integral, Real
from typing import Any

import numpy as np

from experiments.crowd_metrics import with_runtime_dt


SCHEMA_VERSION = "0.1-draft"
_MISSING = object()


class SnapshotAdapterError(ValueError):
    """Raised when an upstream runtime cannot be represented safely."""


def _enum_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.name
    return value


def _enum_storage_value(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    return value


def _json_compatible(value: Any) -> Any:
    """Return a strict JSON-compatible copy of an upstream snapshot value.

    B's smoke implementation may expose NumPy scalar values (for example
    ``numpy.float32``) through risk, dose, or other public person fields.
    D snapshots cross browser JSON, CSV detail columns, and result-package
    JSON, so conversion belongs at this read-only D boundary.
    """

    value_type = type(value)
    if value is None or value_type in (str, bool, int):
        return value
    if value_type is float:
        if not math.isfinite(value):
            raise SnapshotAdapterError("snapshot numeric values must be finite")
        return value
    value = _enum_storage_value(value)
    if value is None or isinstance(value, (str, bool)):
        return value
    # Snapshot payloads are overwhelmingly built-in dict/list containers.
    # Handle those before the numeric ABC and NumPy protocol probes below;
    # otherwise every nested value pays several expensive subclass checks.
    # The generic Mapping/list branches remain for duck-typed upstream data.
    value_type = type(value)
    if value_type is dict:
        return {str(key): _json_compatible(item) for key, item in value.items()}
    if value_type in (list, tuple):
        return [_json_compatible(item) for item in value]
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, Real):
        normalized = float(value)
        if not math.isfinite(normalized):
            raise SnapshotAdapterError("snapshot numeric values must be finite")
        return normalized
    item = getattr(value, "item", None)
    if callable(item):
        scalar = item()
        if scalar is not value:
            return _json_compatible(scalar)
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return _json_compatible(tolist())
    if isinstance(value, Mapping):
        return {str(key): _json_compatible(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_compatible(item) for item in value]

    raise SnapshotAdapterError(
        f"snapshot value of type {type(value).__name__} is not JSON-compatible"
    )


def _heading_value(value: Any) -> str | None:
    if value is None:
        return None
    raw = _enum_storage_value(value)
    return str(raw).strip().lower().replace("_", "-")


def _optional_attr(obj: Any, *names: str) -> Any:
    for name in names:
        if isinstance(obj, Mapping) and name in obj:
            return obj[name]
        value = getattr(obj, name, _MISSING)
        if value is not _MISSING:
            return value
    return None


def _person_items(persons: Any) -> list[tuple[Any, Any]]:
    if isinstance(persons, Mapping):
        items = list(persons.items())
    elif isinstance(persons, Iterable):
        items = [(getattr(person, "id", None), person) for person in persons]
    else:
        raise SnapshotAdapterError("simulation.persons must be a mapping or iterable")

    if any(person_id is None for person_id, _ in items):
        raise SnapshotAdapterError("every person must expose a non-null id")
    return sorted(
        items,
        key=lambda item: (
            0 if isinstance(item[0], Integral) else 1,
            int(item[0]) if isinstance(item[0], Integral) else str(item[0]),
        ),
    )


def _matrix_to_lists(
    matrix: Any,
    *,
    width: int,
    height: int,
    field_name: str,
    minimum: float | None = None,
    maximum: float | None = None,
) -> list[list[float]]:
    if matrix is None:
        return []

    if (
        isinstance(matrix, np.ndarray)
        and matrix.ndim == 2
        and matrix.dtype.kind in "biuf"
    ):
        if matrix.shape != (height, width):
            rows, columns = matrix.shape
            raise SnapshotAdapterError(
                f"{field_name} shape must be ({height}, {width}), "
                f"got ({rows}, {columns})"
            )
        if not np.isfinite(matrix).all():
            raise SnapshotAdapterError(
                f"{field_name} must contain only finite numeric values"
            )
        if minimum is not None and np.any(matrix < minimum):
            raise SnapshotAdapterError(
                f"{field_name} values must be at least {minimum:g}"
            )
        if maximum is not None and np.any(matrix > maximum):
            raise SnapshotAdapterError(
                f"{field_name} values must be at most {maximum:g}"
            )
        if matrix.dtype.kind == "f":
            return matrix.tolist()
        return matrix.astype(float).tolist()

    raw = matrix.tolist() if hasattr(matrix, "tolist") else matrix
    rows = [list(row) for row in raw]
    if len(rows) != height or any(len(row) != width for row in rows):
        raise SnapshotAdapterError(
            f"{field_name} shape must be ({height}, {width}), "
            f"got ({len(rows)}, {len(rows[0]) if rows else 0})"
        )

    normalized: list[list[float]] = []
    for row in rows:
        normalized_row: list[float] = []
        for value in row:
            if not isinstance(value, Real):
                raise SnapshotAdapterError(
                    f"{field_name} must contain only numeric values"
                )
            normalized_value = float(value)
            if not math.isfinite(normalized_value):
                raise SnapshotAdapterError(
                    f"{field_name} must contain only finite numeric values"
                )
            if minimum is not None and normalized_value < minimum:
                raise SnapshotAdapterError(
                    f"{field_name} values must be at least {minimum:g}"
                )
            if maximum is not None and normalized_value > maximum:
                raise SnapshotAdapterError(
                    f"{field_name} values must be at most {maximum:g}"
                )
            normalized_row.append(normalized_value)
        normalized.append(normalized_row)
    return normalized


def _smoke_sources_to_dicts(
    sources: Any,
    *,
    width: int,
    height: int,
) -> list[dict[str, Any]]:
    """Normalize B runtime smoke sources for the browser snapshot.

    Source generation remains B's responsibility.  D only preserves the
    source coordinates and optional declared intensity that B exposes.
    """

    if sources is None:
        return []
    if isinstance(sources, (str, bytes)) or not isinstance(sources, Iterable):
        raise SnapshotAdapterError("smoke_sources must be an iterable")

    normalized: list[dict[str, Any]] = []
    for index, source in enumerate(sources):
        x = _optional_attr(source, "x", "source_x")
        y = _optional_attr(source, "y", "source_y")
        if (
            isinstance(x, bool)
            or isinstance(y, bool)
            or not isinstance(x, Integral)
            or not isinstance(y, Integral)
        ):
            raise SnapshotAdapterError(
                f"smoke_sources[{index}] must expose integer x and y"
            )
        x, y = int(x), int(y)
        if not (0 <= x < width and 0 <= y < height):
            raise SnapshotAdapterError(
                f"smoke_sources[{index}] position ({x}, {y}) is outside the grid"
            )

        intensity = _optional_attr(source, "intensity", "source_intensity")
        item: dict[str, Any] = {"x": x, "y": y}
        if intensity is not None:
            if isinstance(intensity, bool) or not isinstance(intensity, Real):
                raise SnapshotAdapterError(
                    f"smoke_sources[{index}].intensity must be numeric when provided"
                )
            intensity = float(intensity)
            if not math.isfinite(intensity) or intensity < 0:
                raise SnapshotAdapterError(
                    f"smoke_sources[{index}].intensity must be finite and non-negative"
                )
            item["intensity"] = intensity
        normalized.append(item)
    return normalized


def _relation_to_dict(relation: Any) -> dict[str, Any]:
    return {
        "person_a_id": _optional_attr(
            relation, "person_a_id", "from", "source_person_id"
        ),
        "person_b_id": _optional_attr(
            relation, "person_b_id", "to", "target_person_id"
        ),
        "relation_type": _enum_storage_value(
            _optional_attr(relation, "relation_type")
        ),
        "strength": _optional_attr(relation, "strength"),
        "trust": _optional_attr(relation, "trust"),
    }


class CaSnapshotAdapter:
    """Read-only adapter for the current B simulation object."""

    def __init__(
        self,
        *,
        run_id: str,
        time_step_s: float = 0.5,
        schema_version: str = SCHEMA_VERSION,
        random_seed: int | None = None,
    ) -> None:
        if not run_id:
            raise ValueError("run_id must not be empty")
        if time_step_s <= 0:
            raise ValueError("time_step_s must be greater than zero")

        self.run_id = run_id
        self.time_step_s = float(time_step_s)
        self.schema_version = schema_version
        self.random_seed = random_seed
        # A/B's dense grid topology is immutable for the lifetime of one
        # runner.  Keeping its already-validated browser representation avoids
        # rebuilding 100k+ static cell types on every D snapshot.
        self._static_grid: dict[str, Any] | None = None
        # The normalised guidance topology belongs to this runner, not to the
        # mutable snapshot handed to callers. No cross-session identity cache.
        self._guidance_grid: tuple[int, int, tuple[str, ...]] | None = None
        self._grid_source: Any = None
        self._grid_revision: Any = None

    def _movement_metrics(self, simulation: Any, people: list[dict[str, Any]]) -> dict[str, Any]:
        """D 侧行为指标：换出口 / 冲突 / 出口使用。

        群体级：switch_total、conflict_total、conflict_lost_total、exit_usage
        个体级：switch_counts（pid -> 次数）
        """
        chooser = getattr(simulation, "exit_chooser", None)
        stats = dict(getattr(simulation, "movement_stats", {}) or {})
        switch_total = int(
            getattr(chooser, "switch_total", stats.get("switch_total", 0)) or 0
        )
        switch_counts = {
            str(pid): int(count)
            for pid, count in (getattr(chooser, "switch_counts", {}) or {}).items()
        }
        usage: dict[str, int] = {}
        for person in people:
            if not person.get("evacuated"):
                continue
            exit_id = (
                person.get("actual_exit_entity")
                or person.get("actual_exit_cell")
                or person.get("actual_exit")
            )
            if exit_id:
                usage[str(exit_id)] = usage.get(str(exit_id), 0) + 1
        n = max(1, len(people))
        return {
            "switch_total": switch_total,
            "switch_per_person": switch_total / n,
            "switch_counts": switch_counts,
            "conflict_total": int(stats.get("conflict_total", 0) or 0),
            "conflict_lost_total": int(stats.get("conflict_lost_total", 0) or 0),
            "movement_stats": stats,
            "exit_usage": usage,
        }

    def capture(self, simulation: Any) -> dict[str, Any]:
        """Capture one immutable-by-convention D snapshot.

        Missing upstream fields remain ``None`` or empty containers.  The
        adapter never fabricates target exits, risks, information states,
        congestion, conflicts, or strategy decisions.
        """

        grid = getattr(simulation, "grid", None)
        if grid is None:
            raise SnapshotAdapterError("simulation.grid is required")

        width = int(getattr(grid, "width"))
        height = int(getattr(grid, "height"))
        if width <= 0 or height <= 0:
            raise SnapshotAdapterError("grid width and height must be positive")
        cells = list(getattr(grid, "cells", []))
        if len(cells) != width * height:
            raise SnapshotAdapterError(
                f"grid.cells must contain exactly {width * height} cells"
            )

        grid_revision = getattr(grid, "d_map_revision", None)
        if (self._static_grid is None or grid is not self._grid_source
                or grid_revision != self._grid_revision):
            cell_type: list[list[Any]] = []
            for y in range(height):
                row: list[Any] = []
                for x in range(width):
                    cell = cells[y * width + x]
                    if int(getattr(cell, "x")) != x or int(getattr(cell, "y")) != y:
                        raise SnapshotAdapterError(
                            "grid.cells must use dense row-major order: "
                            "grid.cells[y * width + x]"
                        )
                    row.append(_enum_storage_value(getattr(cell, "cell_type")))
                cell_type.append(row)

            raw_cell_size = _optional_attr(grid, "cell_size")
            if raw_cell_size is None or float(raw_cell_size) <= 0:
                raise SnapshotAdapterError("grid.cell_size must be greater than zero")
            raw_alarm_cells = _optional_attr(grid, "d_alarm_cells") or []
            if not isinstance(raw_alarm_cells, list):
                raise SnapshotAdapterError("D map alarm markers must be a list")
            alarm_cells: list[dict[str, int]] = []
            for marker in raw_alarm_cells:
                x, y = _optional_attr(marker, "x"), _optional_attr(marker, "y")
                if not isinstance(x, Integral) or not isinstance(y, Integral) or not (0 <= x < width and 0 <= y < height):
                    raise SnapshotAdapterError("D map alarm marker is outside the grid")
                alarm_cells.append({"x": int(x), "y": int(y)})
            self._static_grid = {
                "width": width,
                "height": height,
                "cell_size": float(raw_cell_size),
                "cell_type": cell_type,
                "alarm_cells": alarm_cells,
            }
            self._grid_source = grid
            self._grid_revision = grid_revision
            self._guidance_grid = (
                width, height,
                tuple(str(value).strip().lower() for row in cell_type for value in row),
            )

        step = int(getattr(simulation, "current_step", 0))
        if step < 0:
            raise SnapshotAdapterError("current_step must be non-negative")

        config = getattr(simulation, "config", None)
        scenario_id = _optional_attr(config, "scenario_id")
        if scenario_id is None or str(scenario_id).strip() == "":
            raise SnapshotAdapterError("simulation.config.scenario_id is required")
        random_seed = self.random_seed
        if random_seed is None:
            random_seed = _optional_attr(config, "random_seed")
        parameters = getattr(config, "parameters", None)
        if random_seed is None and isinstance(parameters, Mapping):
            random_seed = parameters.get("random_seed")
        raw_analysis_contract = (
            parameters.get("d_analysis_contract") if isinstance(parameters, Mapping) else None
        )
        try:
            analysis_contract = with_runtime_dt(
                raw_analysis_contract if isinstance(raw_analysis_contract, Mapping) else None,
                dt_s=self.time_step_s,
            )
        except ValueError as exc:
            raise SnapshotAdapterError("invalid D analysis contract") from exc
        self._static_grid["physical_cell_size_m"] = analysis_contract[
            "physical_scale"
        ]["value"]

        smoke_sim = getattr(simulation, "smoke_sim", None)
        public_smoke_matrix = _optional_attr(simulation, "smoke_matrix")
        smoke_field = _matrix_to_lists(
            public_smoke_matrix
            if public_smoke_matrix is not None
            else getattr(smoke_sim, "smoke_matrix", None),
            width=width,
            height=height,
            field_name="smoke_field",
            minimum=0.0,
        )
        risk_field = _matrix_to_lists(
            _optional_attr(simulation, "risk_field", "risk_matrix"),
            width=width,
            height=height,
            field_name="risk_field",
        )
        congestion_field = _matrix_to_lists(
            _optional_attr(simulation, "congestion_field", "congestion_matrix"),
            width=width,
            height=height,
            field_name="congestion_field",
            minimum=0.0,
            maximum=1.0,
        )
        smoke_sources = _smoke_sources_to_dicts(
            _optional_attr(simulation, "smoke_sources"),
            width=width,
            height=height,
        )

        evacuated_fallback = getattr(simulation, "_evacuated_status", {})
        if not isinstance(evacuated_fallback, Mapping):
            evacuated_fallback = {}

        people: list[dict[str, Any]] = []
        seen_ids: set[Any] = set()
        for mapping_id, person in _person_items(getattr(simulation, "persons", None)):
            person_id = getattr(person, "id", mapping_id)
            if isinstance(getattr(simulation, "persons", None), Mapping):
                if mapping_id != person_id:
                    raise SnapshotAdapterError(
                        "simulation.persons key must match person.id"
                    )
            if (
                isinstance(person_id, bool)
                or not isinstance(person_id, Integral)
                or int(person_id) < 0
            ):
                raise SnapshotAdapterError(
                    "person_id must be a globally unique non-negative integer"
                )
            person_id = int(person_id)
            if person_id in seen_ids:
                raise SnapshotAdapterError(f"duplicate person id: {person_id!r}")
            seen_ids.add(person_id)

            x = int(getattr(person, "x"))
            y = int(getattr(person, "y"))
            if not (0 <= x < width and 0 <= y < height):
                raise SnapshotAdapterError(
                    f"person {person_id!r} position ({x}, {y}) is outside the grid"
                )

            raw_evacuated = _optional_attr(person, "evacuated")
            if raw_evacuated is None and person_id in evacuated_fallback:
                raw_evacuated = evacuated_fallback[person_id]
            if raw_evacuated is None:
                raw_evacuated = False
            evacuated = bool(raw_evacuated)

            target_exit = _optional_attr(person, "target_exit_id", "target_exit")
            if target_exit is not None and hasattr(target_exit, "id"):
                target_exit = target_exit.id

            smoke_concentration = (
                smoke_field[y][x] if smoke_field else None
            )
            status = _optional_attr(person, "status")
            if status is None and evacuated:
                status = "EVACUATED"

            info_history = _optional_attr(person, "info_source_history")
            if info_history is None:
                normalized_info_history: list[Any] = []
            elif isinstance(info_history, (list, tuple)):
                normalized_info_history = list(info_history)
            else:
                normalized_info_history = [info_history]
            actual_exit = _optional_attr(person, "actual_exit")
            actual_exit_cell = _optional_attr(person, "actual_exit_cell")
            if actual_exit_cell is None:
                actual_exit_cell = actual_exit
            people.append(
                {
                    "person_id": person_id,
                    "x": x,
                    "y": y,
                    "heading": _heading_value(_optional_attr(person, "heading")),
                    "status": _enum_value(status),
                    "target_exit": target_exit,
                    # ``actual_exit`` is the untouched B cell-level value.
                    # Entity aliases are D-side metadata for aggregation only.
                    "actual_exit": actual_exit,
                    "actual_exit_cell": actual_exit_cell,
                    "actual_exit_entity": _optional_attr(person, "actual_exit_entity"),
                    "evacuated": evacuated,
                    "is_dead": bool(_optional_attr(person, "is_dead") or False),
                    "smoke": smoke_concentration,
                    "smoke_concentration": smoke_concentration,
                    "risk": _optional_attr(person, "risk", "risk_value"),
                    "dose": _optional_attr(person, "dose", "smoke_dose"),
                    "group_id": _optional_attr(person, "group_id"),
                    "info_state": _enum_value(_optional_attr(person, "info_state")),
                    "info_source": _optional_attr(person, "info_source"),
                    "info_source_history": normalized_info_history,
                    "receive_time": _optional_attr(
                        person, "receive_time", "first_alert_time"
                    ),
                    "follow_target": _optional_attr(person, "follow_target"),
                    "is_waiting": bool(_optional_attr(person, "is_waiting") or False),
                    "profile": _optional_attr(person, "profile"),
                    "speed": _optional_attr(person, "speed"),
                    "is_panicked": bool(_optional_attr(person, "is_panicked") or False),
                    "panic_level": _optional_attr(person, "panic_level"),
                    "speed_current": _optional_attr(person, "speed_current"),
                    "danger_pressure": _optional_attr(person, "danger_pressure"),
                    "danger_urgent": bool(_optional_attr(person, "danger_urgent") or False),
                    "impatience": _optional_attr(person, "impatience"),
                    "speed_multiplier": _optional_attr(person, "speed_multiplier"),
                }
            )

        c_runtime_state = _optional_attr(simulation, "c_runtime_state")
        control_state = (
            c_runtime_state.get("control_strategy")
            if isinstance(c_runtime_state, Mapping)
            else None
        )
        raw_closed_exits = (
            control_state.get("closed_exits")
            if isinstance(control_state, Mapping)
            else None
        )
        closure_state_available = isinstance(raw_closed_exits, (list, tuple, set))
        closed_exit_ids = {
            str(exit_id)
            for exit_id in (raw_closed_exits or [])
            if exit_id not in (None, "")
        }
        extra_meta = getattr(simulation, "d_adapter_meta", None)
        exit_topology = (
            extra_meta.get("exit_topology")
            if isinstance(extra_meta, Mapping)
            else None
        )
        raw_cell_to_entity = (
            exit_topology.get("cell_to_entity")
            if isinstance(exit_topology, Mapping)
            else None
        )
        cell_to_entity = {
            str(cell_id): str(entity_id)
            for cell_id, entity_id in (raw_cell_to_entity or {}).items()
            if cell_id not in (None, "") and entity_id not in (None, "")
        } if isinstance(raw_cell_to_entity, Mapping) else {}

        exits: list[dict[str, Any]] = []
        for exit_obj in getattr(config, "exits", []) if config is not None else []:
            exit_id = _optional_attr(exit_obj, "id", "exit_id")
            exits.append(
                {
                    "exit_id": exit_id,
                    "exit_entity_id": cell_to_entity.get(str(exit_id)),
                    "is_open": (
                        str(exit_id) not in closed_exit_ids
                        if closure_state_available
                        else None
                    ),
                    "queue_length": _optional_attr(exit_obj, "queue_length"),
                }
            )

        exit_entities: list[dict[str, Any]] = []
        raw_exit_entities = list(_optional_attr(simulation, "exit_entities") or [])
        cells_by_entity: dict[str, set[str]] = {}
        for cell_id, entity_id in cell_to_entity.items():
            cells_by_entity.setdefault(entity_id, set()).add(cell_id)
        for raw_entity in raw_exit_entities:
            if not isinstance(raw_entity, Mapping):
                continue
            entity = dict(raw_entity)
            entity_id = str(entity.get("exit_entity_id", ""))
            member_ids = cells_by_entity.get(entity_id, set())
            entity["is_open"] = (
                entity_id not in closed_exit_ids
                and (not member_ids or not member_ids.issubset(closed_exit_ids))
                if closure_state_available
                else None
            )
            exit_entities.append(entity)

        if closure_state_available:
            if exit_entities:
                valid_exit_ids = [
                    str(entity["exit_entity_id"])
                    for entity in exit_entities
                    if entity.get("exit_entity_id") not in (None, "")
                    and entity.get("is_open") is True
                ]
                representation = "entity"
            else:
                valid_exit_ids = [
                    str(exit_item["exit_id"])
                    for exit_item in exits
                    if exit_item.get("exit_id") not in (None, "")
                    and exit_item.get("is_open") is True
                ]
                representation = "cell"
            exit_universe = {
                "status": "available",
                "representation": representation,
                "valid_exit_ids": valid_exit_ids,
                "closed_exit_ids": sorted(closed_exit_ids),
                "source": "C control_strategy.closed_exits + D exit topology",
            }
        else:
            exit_universe = {
                "status": "unavailable",
                "representation": "entity" if exit_entities else "cell",
                "valid_exit_ids": [],
                "closed_exit_ids": [],
                "source": "NA: current exit closure state was not published",
            }

        relations: list[dict[str, Any]] = []
        for index, relation in enumerate(
            getattr(config, "relations", []) if config is not None else []
        ):
            normalized_relation = _relation_to_dict(relation)
            for endpoint in ("person_a_id", "person_b_id"):
                endpoint_id = normalized_relation[endpoint]
                if (
                    isinstance(endpoint_id, bool)
                    or not isinstance(endpoint_id, Integral)
                    or int(endpoint_id) < 0
                ):
                    raise SnapshotAdapterError(
                        f"relations[{index}].{endpoint} must be a non-negative integer"
                    )
                endpoint_id = int(endpoint_id)
                if endpoint_id not in seen_ids:
                    raise SnapshotAdapterError(
                        f"relations[{index}].{endpoint} is not in people"
                    )
                normalized_relation[endpoint] = endpoint_id
            if (
                normalized_relation["person_a_id"]
                == normalized_relation["person_b_id"]
            ):
                raise SnapshotAdapterError(
                    f"relations[{index}] must connect two different people"
                )
            if normalized_relation["relation_type"] in (None, ""):
                raise SnapshotAdapterError(
                    f"relations[{index}].relation_type is required"
                )
            relations.append(normalized_relation)

        adapter_meta = {
            "simulation_module": simulation.__class__.__module__,
            "grid_layout_assumption": (
                "integrated B runtime: cells[y * width + x], fields[y][x], "
                "display origin upper; shared A/B/D row-major grid contract"
            ),
            "derived_fields": (
                ["people.status"] if any(
                    person["status"] == "EVACUATED" for person in people
                ) else []
            ),
            "private_fallbacks": (
                ["simulation._evacuated_status"]
                if any(
                    _optional_attr(person, "evacuated") is None
                    for _, person in _person_items(getattr(simulation, "persons", None))
                )
                else []
            ),
            "missing_fields_are_null": True,
            "missing_values_are_not_inferred": True,
            "smoke_value_domain": "B06 raw dimensionless concentration in [0, 1]; smoke_matrix[y][x]",
            "smoke_source_input": "B runtime smoke_sources; coordinates use (x, y)",
            "physical_scale_warning": analysis_contract["physical_scale"].get("warning"),
        }
        if isinstance(extra_meta, Mapping):
            adapter_meta.update(dict(extra_meta))

        raw_movement_stats = _optional_attr(simulation, "movement_stats")
        movement_stats = (
            dict(raw_movement_stats)
            if isinstance(raw_movement_stats, Mapping)
            else {}
        )
        from experiments.lambda_experiment import lambda_capability
        movement_parameters = (
            parameters.get("movement")
            if isinstance(parameters, Mapping)
            else None
        )
        panic_parameters = (
            movement_parameters.get("panic")
            if isinstance(movement_parameters, Mapping)
            else None
        )
        lambda_value = (
            panic_parameters.get("panic_to_risk_gain")
            if isinstance(panic_parameters, Mapping)
            else None
        )

        payload = {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "scenario_id": scenario_id,
            "random_seed": random_seed,
            "step": step,
            "time_step": self.time_step_s,
            "time_s": step * self.time_step_s,
            "analysis_contract": analysis_contract,
            "grid": self._static_grid,
            "alarm_cells": self._static_grid["alarm_cells"],
            "people": people,
            "exits": exits,
            "exit_entities": exit_entities,
            "exit_universe": exit_universe,
            "guides": list(_optional_attr(simulation, "guides") or []),
            "c_runtime": c_runtime_state,
            "runtime_metrics": movement_stats,
            "capabilities": {"lambda_experiment": lambda_capability()},
            "experiment_config": {
                "lambda": lambda_value,
                "movement": dict(movement_parameters)
                if isinstance(movement_parameters, Mapping)
                else None,
            },
            "fields": {
                "smoke_field": smoke_field,
                "smoke_sources": smoke_sources,
                # B06 does not yet publish these fields on EvacEngine.  The
                # D adapter transparently projects B06's real smoke output.
                "max_smoke_concentration": _optional_attr(
                    simulation, "max_smoke_concentration"
                ),
                "alarm_triggered": _optional_attr(simulation, "alarm_triggered"),
                "alarm_source": _optional_attr(simulation, "alarm_source"),
                "max_smoke_source": _optional_attr(simulation, "max_smoke_source"),
                "risk_field": risk_field,
                "congestion_field": congestion_field,
            },
            "metrics": self._movement_metrics(simulation, people),
            "relations": relations,
            "events": [],
            "strategy_state": {},
            "adapter_meta": adapter_meta,
        }
        # Guidance is generated from this exact normalized snapshot.  It is a
        # read-only D-side annotation, never an input to B's movement layer.
        from experiments.guidance_interface import GuidanceError, generate_guidance, unavailable_guidance

        try:
            payload["guidance"] = generate_guidance(
                payload,
                _validated_grid=self._guidance_grid,
                _validated_smoke_field=smoke_field if smoke_field else None,
            )
        except GuidanceError as exc:
            payload["guidance"] = unavailable_guidance(payload, str(exc))
        # ``smoke_field`` has already been checked and normalized to Python
        # floats by ``_matrix_to_lists``.  The static grid is likewise
        # validated on first capture.  Avoid a second full recursive walk of
        # both 100k+ cell matrices for every subsequent frame.
        static_grid = payload.pop("grid")
        smoke_field = payload["fields"].pop("smoke_field")
        normalized = _json_compatible(payload)
        # Keep the internal static representation private. The public snapshot
        # is mutable; an editor/test must not corrupt later snapshots or the
        # immutable guidance topology by changing a previously returned row.
        normalized["grid"] = {
            **static_grid,
            "cell_type": [row.copy() for row in static_grid["cell_type"]],
            "alarm_cells": [marker.copy() for marker in static_grid["alarm_cells"]],
        }
        normalized["fields"]["smoke_field"] = smoke_field
        return normalized
