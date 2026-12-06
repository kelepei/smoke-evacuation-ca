"""D-side, recommendation-only evacuation guidance.

This module intentionally consumes normalized D snapshots and never writes a
target, position, or behavior back to B's CA runtime.  It gives a reviewable
baseline for future guidance research: each live person is compared against
physical (entity-level) exits using the real spatial smoke field and a
shortest feasible grid path.
"""

from __future__ import annotations

import csv
import heapq
import json
import math
from array import array
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping


POLICY_ID = "smoke_distance_baseline_v1"
SCHEMA_VERSION = "guidance.v1"
DEFAULT_SMOKE_WEIGHT = 0.7
DEFAULT_DISTANCE_WEIGHT = 0.3

_NEIGHBORS = (
    (-1, -1, math.sqrt(2.0)),
    (0, -1, 1.0),
    (1, -1, math.sqrt(2.0)),
    (-1, 0, 1.0),
    (1, 0, 1.0),
    (-1, 1, math.sqrt(2.0)),
    (0, 1, 1.0),
    (1, 1, math.sqrt(2.0)),
)
_BLOCKED_CELL_TYPES = {"wall", "obstacle", "smoke_source"}


class GuidanceError(ValueError):
    """Raised for an invalid D-normalized guidance input."""


def unavailable_guidance(snapshot: Mapping[str, Any], reason: str) -> dict[str, Any]:
    """Return the stable unavailable branch of the live guidance contract."""

    fields = snapshot.get("fields")
    fields = fields if isinstance(fields, Mapping) else {}
    return {
        "schema_version": SCHEMA_VERSION,
        "status": "unavailable",
        "policy_id": POLICY_ID,
        "trigger": {
            "mode": "alarm",
            "alarm_triggered": fields.get("alarm_triggered"),
            "max_smoke_concentration": _finite_number(fields.get("max_smoke_concentration")),
        },
        "generated_step": snapshot.get("step"),
        "generated_time_s": _finite_number(snapshot.get("time_s")),
        "recommendations": [],
        "unavailable_reason": reason,
    }


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


def _normalise_field(raw: Any, width: int, height: int) -> list[list[float]] | None:
    if not isinstance(raw, list) or len(raw) != height:
        return None
    field: list[list[float]] = []
    for row in raw:
        if not isinstance(row, list) or len(row) != width:
            return None
        parsed: list[float] = []
        for value in row:
            numeric = _finite_number(value)
            if numeric is None or numeric < 0.0:
                return None
            parsed.append(numeric)
        field.append(parsed)
    return field


def _normalise_grid(snapshot: Mapping[str, Any]) -> tuple[int, int, list[str]]:
    grid = snapshot.get("grid")
    if not isinstance(grid, Mapping):
        raise GuidanceError("snapshot.grid is required")
    width = grid.get("width")
    height = grid.get("height")
    if isinstance(width, bool) or isinstance(height, bool):
        raise GuidanceError("snapshot.grid width and height must be integers")
    if not isinstance(width, int) or not isinstance(height, int) or width <= 0 or height <= 0:
        raise GuidanceError("snapshot.grid width and height must be positive integers")
    cell_types = grid.get("cell_type")
    if not isinstance(cell_types, list):
        raise GuidanceError("snapshot.grid.cell_type must be a dense layout")
    # CaSnapshotAdapter publishes rows; retain flat support for older D
    # snapshot fixtures without changing the row-major indexing contract.
    if len(cell_types) == height and all(isinstance(row, list) and len(row) == width for row in cell_types):
        return width, height, [str(value).strip().lower() for row in cell_types for value in row]
    if len(cell_types) == width * height:
        return width, height, [str(value).strip().lower() for value in cell_types]
    raise GuidanceError("snapshot.grid.cell_type must be a dense row-major layout")


def _entities(raw_entities: Any, width: int, height: int) -> list[tuple[str, tuple[tuple[int, int], ...]]]:
    if not isinstance(raw_entities, list):
        return []
    entities: list[tuple[str, tuple[tuple[int, int], ...]]] = []
    for raw in raw_entities:
        if not isinstance(raw, Mapping):
            continue
        if (raw.get("available") is False or raw.get("passable") is False
                or raw.get("is_open") is False):
            continue
        entity_id = raw.get("exit_entity_id")
        members = raw.get("member_cells")
        if entity_id in (None, "") or not isinstance(members, list):
            continue
        cells: list[tuple[int, int]] = []
        for member in members:
            if (
                not isinstance(member, (list, tuple))
                or len(member) != 2
                or isinstance(member[0], bool)
                or isinstance(member[1], bool)
                or not isinstance(member[0], int)
                or not isinstance(member[1], int)
            ):
                continue
            x, y = int(member[0]), int(member[1])
            if 0 <= x < width and 0 <= y < height:
                cells.append((x, y))
        if cells:
            entities.append((str(entity_id), tuple(sorted(set(cells), key=lambda cell: (cell[1], cell[0])))))
    return entities


def _is_traversable(x: int, y: int, width: int, height: int, cell_types: list[str]) -> bool:
    return 0 <= x < width and 0 <= y < height and cell_types[y * width + x] not in _BLOCKED_CELL_TYPES


def _multi_source_shortest_paths(
    *,
    goals: Iterable[tuple[int, int]],
    width: int,
    height: int,
    cell_types: tuple[str, ...],
    passable: bytearray | None = None,
) -> tuple[array, array]:
    """Return distance and parent tables for every cell to the nearest goal.

    One traversal is built per physical exit and cached by
    ``_exit_route_tables``.  The hot loop uses a flat passable mask and local
    bindings so the first alarm step remains bounded on slower machines.
    """

    cell_count = width * height
    if passable is None:
        passable = bytearray(
            1 if value not in _BLOCKED_CELL_TYPES else 0 for value in cell_types
        )
    distances = array('d', [math.inf]) * cell_count
    previous = array('i', [-1]) * cell_count
    frontier: list[tuple[float, int, int]] = []
    heappush = heapq.heappush
    heappop = heapq.heappop

    for gx, gy in sorted(set(goals), key=lambda cell: (cell[1], cell[0])):
        if not (0 <= gx < width and 0 <= gy < height):
            continue
        goal_index = gy * width + gx
        if not passable[goal_index]:
            continue
        if distances[goal_index] != 0.0:
            distances[goal_index] = 0.0
            heappush(frontier, (0.0, gx, gy))

    while frontier:
        distance, x, y = heappop(frontier)
        current_index = y * width + x
        if distance != distances[current_index]:
            continue
        for dx, dy, cost in _NEIGHBORS:
            nx, ny = x + dx, y + dy
            if nx < 0 or nx >= width or ny < 0 or ny >= height:
                continue
            neighbor_index = ny * width + nx
            if not passable[neighbor_index]:
                continue
            # Do not let a diagonal move clip through two blocked orthogonal cells.
            if dx and dy and (
                not passable[y * width + x + dx]
                or not passable[(y + dy) * width + x]
            ):
                continue
            candidate = distance + cost
            if candidate < distances[neighbor_index]:
                distances[neighbor_index] = candidate
                previous[neighbor_index] = current_index
                heappush(frontier, (candidate, nx, ny))
    return distances, previous


@lru_cache(maxsize=3)
def _exit_route_tables(
    width: int,
    height: int,
    cell_types: tuple[str, ...],
    entities: tuple[tuple[str, tuple[tuple[int, int], ...]], ...],
) -> tuple[tuple[str, array, array], ...]:
    """Build route trees once per map/exit topology, not once per person."""

    tables: list[tuple[str, array, array]] = []
    passable = bytearray(
        1 if value not in _BLOCKED_CELL_TYPES else 0 for value in cell_types
    )
    for entity_id, member_cells in entities:
        distances, previous = _multi_source_shortest_paths(
            goals=member_cells,
            width=width,
            height=height,
            cell_types=cell_types,
            passable=passable,
        )
        tables.append((entity_id, distances, previous))
    return tuple(tables)


def _mean_smoke_on_route(
    start_index: int,
    previous: array,
    smoke_values: list[float],
) -> float | None:
    total = 0.0
    count = 0
    current = start_index
    while current != -1:
        total += smoke_values[current]
        count += 1
        current = int(previous[current])
    return total / count if count else None


def _normalise_costs(candidates: list[dict[str, Any]], key: str, target: str) -> None:
    values = [float(candidate[key]) for candidate in candidates]
    minimum, maximum = min(values), max(values)
    if math.isclose(minimum, maximum, rel_tol=0.0, abs_tol=1e-12):
        for candidate in candidates:
            candidate[target] = 0.0
        return
    span = maximum - minimum
    for candidate in candidates:
        candidate[target] = (float(candidate[key]) - minimum) / span


def warm_guidance_route_cache(snapshot: Mapping[str, Any]) -> bool:
    """Build static exit route trees before live stepping begins.

    The first alarm otherwise pays the whole-map route construction cost inside
    one browser step.  Moving that work to session initialization makes the
    runtime cadence stable, especially on slower machines.
    """

    try:
        width, height, cell_types = _normalise_grid(snapshot)
    except GuidanceError:
        return False
    entities = _entities(snapshot.get("exit_entities"), width, height)
    if not entities:
        return False
    _exit_route_tables(width, height, tuple(cell_types), tuple(entities))
    return True


def generate_guidance(
    snapshot: Mapping[str, Any],
    *,
    trigger_mode: str = "alarm",
    smoke_weight: float = DEFAULT_SMOKE_WEIGHT,
    distance_weight: float = DEFAULT_DISTANCE_WEIGHT,
    valid_for_steps: int = 1,
    _validated_grid: tuple[int, int, tuple[str, ...]] | None = None,
    _validated_smoke_field: list[list[float]] | None = None,
) -> dict[str, Any]:
    """Return deterministic entity-exit recommendations for one snapshot.

    In ``alarm`` mode, an explicit false alarm leaves the policy inactive.
    ``manual`` is intended for controlled tests/review and remains active even
    when the global alarm is false.  Neither mode mutates ``snapshot``.
    """

    if trigger_mode not in {"alarm", "manual"}:
        raise GuidanceError("trigger_mode must be 'alarm' or 'manual'")
    if not isinstance(valid_for_steps, int) or isinstance(valid_for_steps, bool) or valid_for_steps <= 0:
        raise GuidanceError("valid_for_steps must be a positive integer")
    weights = (float(smoke_weight), float(distance_weight))
    if any(not math.isfinite(value) or value < 0.0 for value in weights) or sum(weights) <= 0.0:
        raise GuidanceError("guidance weights must be finite, non-negative, and not both zero")

    step = snapshot.get("step")
    time_s = _finite_number(snapshot.get("time_s"))
    if not isinstance(step, int) or isinstance(step, bool) or step < 0 or time_s is None:
        raise GuidanceError("snapshot.step and snapshot.time_s are required")
    fields = snapshot.get("fields")
    if not isinstance(fields, Mapping):
        raise GuidanceError("snapshot.fields is required")
    alarm = fields.get("alarm_triggered")
    maximum = _finite_number(fields.get("max_smoke_concentration"))
    output: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "status": "unavailable",
        "step": step,
        "time_s": time_s,
        "generated_step": step,
        "generated_time_s": time_s,
        "trigger": {"mode": trigger_mode, "alarm_triggered": alarm, "max_smoke_concentration": maximum},
        "policy_id": POLICY_ID,
        "policy": {
            "policy_id": POLICY_ID,
            "smoke_weight": weights[0],
            "distance_weight": weights[1],
            "parameter_source": "literature-informed project baseline; not a reproduction of paper odds ratios",
            "academic_fields_used": False,
        },
        "recommendations": [],
        "unavailable_reason": None,
    }
    if trigger_mode == "alarm" and alarm is False:
        output.update({"status": "inactive", "reason_code": "ALARM_NOT_TRIGGERED"})
        return output
    if trigger_mode == "alarm" and alarm is not True:
        output.update({"reason_code": "ALARM_STATE_UNAVAILABLE", "unavailable_reason": "alarm_triggered is unavailable in the normalized runtime snapshot"})
        return output
    if maximum is None:
        output.update({"reason_code": "MAX_SMOKE_UNAVAILABLE", "unavailable_reason": "max_smoke_concentration is unavailable in the normalized runtime snapshot"})
        return output

    # The snapshot adapter has already validated its immutable grid layout and
    # this step's freshly copied smoke matrix.  External callers still take
    # the full validation path, including mutable snapshot inputs.
    if _validated_grid is None:
        width, height, cell_types = _normalise_grid(snapshot)
    else:
        width, height, cell_types = _validated_grid
    smoke_field = (
        _normalise_field(fields.get("smoke_field"), width, height)
        if _validated_smoke_field is None else _validated_smoke_field
    )
    if smoke_field is None:
        output.update({"reason_code": "SMOKE_FIELD_UNAVAILABLE", "unavailable_reason": "smoke_field is unavailable or does not match the normalized grid"})
        return output
    entities = _entities(snapshot.get("exit_entities"), width, height)
    if not entities:
        output.update({"reason_code": "EXIT_ENTITIES_UNAVAILABLE", "unavailable_reason": "no usable entity exits are available in the normalized runtime snapshot"})
        return output

    output["status"] = "active"
    route_tables = _exit_route_tables(
        width,
        height,
        tuple(cell_types),
        tuple(entities),
    )
    smoke_values = [value for row in smoke_field for value in row]
    for person in sorted(snapshot.get("people", []), key=lambda item: int(item.get("person_id", -1)) if isinstance(item, Mapping) else -1):
        if not isinstance(person, Mapping) or person.get("evacuated") is True:
            continue
        person_id, x, y = person.get("person_id"), person.get("x"), person.get("y")
        if any(isinstance(value, bool) or not isinstance(value, int) for value in (person_id, x, y)):
            continue
        candidates: list[dict[str, Any]] = []
        start_index = y * width + x if 0 <= x < width and 0 <= y < height else None
        if start_index is not None:
            for entity_id, distances, previous in route_tables:
                route_distance = float(distances[start_index])
                if not math.isfinite(route_distance):
                    continue
                route_smoke = _mean_smoke_on_route(start_index, previous, smoke_values)
                if route_smoke is None:
                    continue
                candidates.append({
                    "exit_entity_id": entity_id,
                    "route_distance_cost": route_distance,
                    "route_smoke_cost": route_smoke,
                    "feasible": True,
                })
        if not candidates:
            output["recommendations"].append({
                "person_id": person_id,
                "recommended_exit_entity": None,
                "feasible": False,
                "reason_code": "NO_REACHABLE_ENTITY_EXIT",
                "reason_text": "没有找到可通行的实体出口路径。",
                "valid_until_step": step + valid_for_steps,
            })
            continue
        _normalise_costs(candidates, "route_distance_cost", "normalised_distance_cost")
        _normalise_costs(candidates, "route_smoke_cost", "normalised_smoke_cost")
        for candidate in candidates:
            candidate["combined_cost"] = (
                weights[0] * candidate["normalised_smoke_cost"]
                + weights[1] * candidate["normalised_distance_cost"]
            ) / sum(weights)
        chosen = min(candidates, key=lambda item: (item["combined_cost"], item["route_smoke_cost"], item["route_distance_cost"], item["exit_entity_id"]))
        nearest = min(candidates, key=lambda item: (item["route_distance_cost"], item["exit_entity_id"]))
        lower_smoke_than_nearest = chosen["exit_entity_id"] != nearest["exit_entity_id"] and chosen["route_smoke_cost"] < nearest["route_smoke_cost"]
        reason_code = "LOWER_SMOKE_ROUTE" if lower_smoke_than_nearest else "LOWEST_COMBINED_COST"
        reason_text = (
            "在可达实体出口中选择路径平均烟雾更低的方案；烟雾权重高于距离权重。"
            if lower_smoke_than_nearest
            else "在可达实体出口中选择烟雾与路径距离的加权成本最低方案。"
        )
        output["recommendations"].append({
            "person_id": person_id,
            "current_target_exit": person.get("target_exit"),
            "recommended_exit_entity": chosen["exit_entity_id"],
            "score": 1.0 - chosen["combined_cost"],
            "components": {
                "route_distance_cost": chosen["route_distance_cost"],
                "route_smoke_cost": chosen["route_smoke_cost"],
                "normalised_distance_cost": chosen["normalised_distance_cost"],
                "normalised_smoke_cost": chosen["normalised_smoke_cost"],
                "combined_cost": chosen["combined_cost"],
            },
            "feasible": True,
            "reason_code": reason_code,
            "reason_text": reason_text,
            "valid_until_step": step + valid_for_steps,
        })
    return output


def write_guidance_artifacts(guidance: Mapping[str, Any], output_dir: str | Path) -> None:
    """Persist a transparent recommendation artifact without touching B logs."""

    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    (destination / "guidance_recommendations.json").write_text(
        json.dumps(guidance, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    rows = guidance.get("recommendations")
    fieldnames = [
        "step", "time_s", "person_id", "recommended_exit_entity", "route_distance_cost",
        "route_smoke_cost", "combined_cost", "reason_code", "policy_id", "alarm_triggered",
        "max_smoke_concentration", "feasible",
    ]
    with (destination / "guidance_events.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fieldnames)
        writer.writeheader()
        for recommendation in rows if isinstance(rows, list) else []:
            if not isinstance(recommendation, Mapping):
                continue
            components = recommendation.get("components")
            components = components if isinstance(components, Mapping) else {}
            trigger = guidance.get("trigger")
            trigger = trigger if isinstance(trigger, Mapping) else {}
            policy = guidance.get("policy")
            policy = policy if isinstance(policy, Mapping) else {}
            writer.writerow({
                "step": guidance.get("step"), "time_s": guidance.get("time_s"),
                "person_id": recommendation.get("person_id"),
                "recommended_exit_entity": recommendation.get("recommended_exit_entity"),
                "route_distance_cost": components.get("route_distance_cost"),
                "route_smoke_cost": components.get("route_smoke_cost"),
                "combined_cost": components.get("combined_cost"),
                "reason_code": recommendation.get("reason_code"),
                "policy_id": policy.get("policy_id"),
                "alarm_triggered": trigger.get("alarm_triggered"),
                "max_smoke_concentration": trigger.get("max_smoke_concentration"),
                "feasible": recommendation.get("feasible"),
            })
