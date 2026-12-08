from __future__ import annotations

import json
import unittest
from unittest.mock import patch
from types import SimpleNamespace

import numpy as np

from core.schema import Cell, CellType, Exit, Grid, Relation
from experiments.b_runtime_adapter import EvacEngineRuntimeAdapter
from scenarios.mock_data import build_base_scene
from simulation.evac_simulation import EvacEngine
from visualization.ca_snapshot_adapter import (
    CaSnapshotAdapter,
    SnapshotAdapterError,
    _matrix_to_lists,
)


class MatrixToListsTests(unittest.TestCase):
    def test_numpy_real_matrices_preserve_shape_values_and_float_output(self) -> None:
        for dtype in (np.bool_, np.int32, np.uint16, np.float32, np.float64):
            with self.subTest(dtype=dtype):
                matrix = np.asarray([[0, 1], [2, 3]], dtype=dtype)
                result = _matrix_to_lists(
                    matrix, width=2, height=2, field_name="test_field"
                )
                self.assertEqual(matrix.astype(float).tolist(), result)
                self.assertTrue(
                    all(isinstance(value, float) for row in result for value in row)
                )

    def test_none_and_generic_numeric_rows_keep_existing_output_contract(self) -> None:
        self.assertEqual(
            [],
            _matrix_to_lists(None, width=2, height=2, field_name="test_field"),
        )
        self.assertEqual(
            [[1.0, 2.5], [3.0, 4.0]],
            _matrix_to_lists(
                [[1, 2.5], [np.int64(3), np.float32(4)]],
                width=2,
                height=2,
                field_name="test_field",
            ),
        )

    def test_rejects_numpy_and_generic_non_finite_values(self) -> None:
        for value in (np.nan, np.inf, -np.inf):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    SnapshotAdapterError, "finite numeric values"
                ):
                    _matrix_to_lists(
                        np.asarray([[0.0, value]], dtype=np.float64),
                        width=2,
                        height=1,
                        field_name="test_field",
                    )
                with self.assertRaisesRegex(
                    SnapshotAdapterError, "finite numeric values"
                ):
                    _matrix_to_lists(
                        [[0.0, value]],
                        width=2,
                        height=1,
                        field_name="test_field",
                    )

    def test_rejects_wrong_shape_with_existing_error_contract(self) -> None:
        with self.assertRaisesRegex(
            SnapshotAdapterError,
            r"test_field shape must be \(2, 2\), got \(2, 3\)",
        ):
            _matrix_to_lists(
                np.zeros((2, 3), dtype=np.float32),
                width=2,
                height=2,
                field_name="test_field",
            )

    def test_non_matrix_numpy_dimensions_keep_generic_type_error(self) -> None:
        for invalid in (np.asarray(1.0), np.asarray([1.0, 2.0])):
            with self.subTest(shape=invalid.shape):
                with self.assertRaises(TypeError):
                    _matrix_to_lists(
                        invalid,
                        width=2,
                        height=1,
                        field_name="test_field",
                    )

    def test_object_complex_and_non_numeric_values_use_strict_generic_path(self) -> None:
        object_matrix = np.asarray([[1, np.float32(2.5)]], dtype=object)
        self.assertEqual(
            [[1.0, 2.5]],
            _matrix_to_lists(
                object_matrix, width=2, height=1, field_name="test_field"
            ),
        )
        for invalid in (
            np.asarray([[1 + 2j]], dtype=np.complex64),
            np.asarray([["not-a-number"]], dtype=object),
        ):
            with self.subTest(dtype=invalid.dtype):
                with self.assertRaisesRegex(
                    SnapshotAdapterError, "only numeric values"
                ):
                    _matrix_to_lists(
                        invalid, width=1, height=1, field_name="test_field"
                    )


class CaSnapshotAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.simulation = EvacEngineRuntimeAdapter(EvacEngine(build_base_scene()))
        self.simulation.init_simulation()
        self.adapter = CaSnapshotAdapter(run_id="test_run", time_step_s=0.5)

    def test_initial_and_next_snapshot_use_public_b_runtime_state(self) -> None:
        initial = self.adapter.capture(self.simulation)
        self.assertEqual(initial["step"], 0)
        self.assertEqual(initial["time_s"], 0.0)
        self.assertEqual(len(initial["people"]), 3)
        self.assertEqual(initial["grid"]["width"], 20)
        self.assertEqual(initial["grid"]["height"], 12)
        self.assertEqual(len(initial["fields"]["smoke_field"]), 12)
        self.assertEqual(len(initial["fields"]["smoke_field"][0]), 20)

        self.simulation.step()
        next_snapshot = self.adapter.capture(self.simulation)
        self.assertEqual(next_snapshot["step"], 1)
        self.assertEqual(next_snapshot["time_s"], 0.5)
        self.assertEqual(len(next_snapshot["people"]), 3)
        self.assertEqual(
            next_snapshot["fields"]["smoke_field"],
            self.simulation.smoke_matrix.tolist(),
        )

    def test_guidance_grid_is_reused_without_exposing_mutable_cache(self) -> None:
        first = self.adapter.capture(self.simulation)
        cached = self.adapter._guidance_grid
        self.assertIsNotNone(cached)
        first["grid"]["cell_type"][0][0] = "changed by caller"
        self.assertNotEqual("changed by caller", cached[2][0])
        with patch("experiments.guidance_interface._normalise_grid", side_effect=AssertionError("redundant grid scan")), patch(
            "experiments.guidance_interface._normalise_field", side_effect=AssertionError("redundant smoke conversion")
        ):
            second = self.adapter.capture(self.simulation)
        self.assertNotEqual("changed by caller", second["grid"]["cell_type"][0][0])
        self.assertIs(cached, self.adapter._guidance_grid)

    def test_new_grid_and_explicit_map_revision_invalidate_guidance_topology(self) -> None:
        self.adapter.capture(self.simulation)
        previous = self.adapter._guidance_grid
        self.simulation.grid.d_map_revision = 1
        self.simulation.grid.cells[0].cell_type = CellType.WALL
        revised = self.adapter.capture(self.simulation)
        self.assertEqual("wall", revised["grid"]["cell_type"][0][0])
        self.assertIsNot(previous, self.adapter._guidance_grid)
        previous = self.adapter._guidance_grid
        old_grid = self.simulation._engine.grid
        self.simulation._engine.grid = Grid(
            width=old_grid.width, height=old_grid.height,
            cells=[Cell(x=c.x, y=c.y, cell_type=c.cell_type) for c in old_grid.cells],
        )
        switched = self.adapter.capture(self.simulation)
        self.assertIsNot(previous, self.adapter._guidance_grid)
        self.assertEqual("wall", switched["grid"]["cell_type"][0][0])

    def test_new_adapter_does_not_reuse_previous_session_cache(self) -> None:
        self.adapter.capture(self.simulation)
        fresh = CaSnapshotAdapter(run_id="other_session", time_step_s=0.5)
        fresh.capture(self.simulation)
        self.assertIsNot(self.adapter._guidance_grid, fresh._guidance_grid)

    def test_large_map_fields_are_current_on_every_step(self) -> None:
        width, height = 250, 200
        simulation = SimpleNamespace(
            grid=SimpleNamespace(
                width=width,
                height=height,
                cell_size=0.5,
                cells=[
                    Cell(x=x, y=y, cell_type=CellType.FREE)
                    for y in range(height)
                    for x in range(width)
                ],
                d_alarm_cells=[],
            ),
            config=SimpleNamespace(
                scenario_id="large_matrix_fidelity",
                random_seed=42,
                parameters={},
                exits=[],
                relations=[],
            ),
            current_step=0,
            smoke_matrix=np.zeros((height, width), dtype=np.float64),
            risk_field=np.zeros((height, width), dtype=np.float64),
            congestion_field=np.zeros((height, width), dtype=np.float64),
            persons={},
            movement_stats={},
        )
        adapter = CaSnapshotAdapter(run_id="large_matrix_fidelity", time_step_s=0.5)

        first = adapter.capture(simulation)
        self.assertEqual(0.0, first["fields"]["smoke_field"][10][20])

        simulation.current_step = 1
        simulation.smoke_matrix[10, 20] = 0.75
        simulation.risk_field[10, 20] = 0.5
        simulation.congestion_field[10, 20] = 0.25
        second = adapter.capture(simulation)

        self.assertEqual(0.75, second["fields"]["smoke_field"][10][20])
        self.assertEqual(0.5, second["fields"]["risk_field"][10][20])
        self.assertEqual(0.25, second["fields"]["congestion_field"][10][20])

    def test_snapshot_keeps_b_switch_counts_and_d_runtime_metrics_separate(self) -> None:
        chooser = self.simulation.exit_chooser
        chooser.switch_total = 3
        chooser.switch_counts = {1: 2, 2: 1}
        self.simulation._engine.movement_stats["switch_total"] = 3
        self.simulation._engine.movement_stats["conflict_total"] = 4

        snapshot = self.adapter.capture(self.simulation)

        self.assertEqual(3, snapshot["metrics"]["switch_total"])
        self.assertEqual({"1": 2, "2": 1}, snapshot["metrics"]["switch_counts"])
        self.assertEqual(4, snapshot["runtime_metrics"]["conflict_total"])
        self.assertIn("capabilities", snapshot)
        self.assertIn("experiment_config", snapshot)

    def test_exit_universe_keeps_open_zero_use_exit_and_excludes_closed_exit(self) -> None:
        self.simulation.config.exits = [
            Exit(id="open_exit", x=4, y=4),
            Exit(id="closed_exit", x=6, y=4),
        ]
        self.simulation._engine.c_runtime_state = {
            "control_strategy": {"closed_exits": ["closed_exit"]}
        }

        snapshot = self.adapter.capture(self.simulation)

        self.assertEqual({}, snapshot["metrics"]["exit_usage"])
        self.assertEqual("available", snapshot["exit_universe"]["status"])
        self.assertEqual("cell", snapshot["exit_universe"]["representation"])
        self.assertEqual(["open_exit"], snapshot["exit_universe"]["valid_exit_ids"])
        self.assertEqual(["closed_exit"], snapshot["exit_universe"]["closed_exit_ids"])
        self.assertEqual(
            {"open_exit": True, "closed_exit": False},
            {item["exit_id"]: item["is_open"] for item in snapshot["exits"]},
        )

    def test_missing_values_remain_null_and_public_evacuation_is_preserved(self) -> None:
        self.simulation.persons[1].evacuated = True
        snapshot = self.adapter.capture(self.simulation)
        person = next(person for person in snapshot["people"] if person["person_id"] == 1)
        self.assertTrue(person["evacuated"])
        self.assertIsNone(person["heading"])
        self.assertIsNone(person["target_exit"])
        self.assertIsNone(person["risk"])
        self.assertEqual(person["info_source_history"], [])
        self.assertEqual(snapshot["adapter_meta"]["private_fallbacks"], [])

    def test_person_smoke_matches_public_field_at_position(self) -> None:
        self.simulation.step()
        snapshot = self.adapter.capture(self.simulation)
        smoke = snapshot["fields"]["smoke_field"]
        for person in snapshot["people"]:
            self.assertEqual(person["smoke_concentration"], smoke[person["y"]][person["x"]])

    def test_normalizes_numpy_scalars_for_browser_and_csv_boundaries(self) -> None:
        person = self.simulation.persons[1]
        person.risk = np.float32(0.25)
        person.dose = np.float64(1.5)
        person.info_source_history = [np.int64(7)]

        snapshot = self.adapter.capture(self.simulation)
        captured = next(item for item in snapshot["people"] if item["person_id"] == 1)

        self.assertIsInstance(captured["risk"], float)
        self.assertIsInstance(captured["dose"], float)
        self.assertEqual([7], captured["info_source_history"])
        json.dumps(snapshot, ensure_ascii=False)

    def test_reads_b_runtime_smoke_sources_for_browser_overlay(self) -> None:
        self.simulation._engine.smoke_sources = [
            SimpleNamespace(x=2, y=3, intensity=np.float32(1.5))
        ]

        snapshot = self.adapter.capture(self.simulation)

        self.assertEqual(
            [{"x": 2, "y": 3, "intensity": 1.5}],
            snapshot["fields"]["smoke_sources"],
        )

    def test_rejects_non_row_major_grid(self) -> None:
        self.simulation.grid.cells[0], self.simulation.grid.cells[1] = (
            self.simulation.grid.cells[1], self.simulation.grid.cells[0]
        )
        with self.assertRaisesRegex(SnapshotAdapterError, "dense row-major order"):
            self.adapter.capture(self.simulation)

    def test_new_adapter_rebuilds_static_grid_for_a_new_runtime_map(self) -> None:
        first = self.adapter.capture(self.simulation)
        self.assertEqual("wall", first["grid"]["cell_type"][0][0])

        # A map import starts a new D runtime and therefore a new adapter.
        # Its cache must be instance-local rather than a cross-map global.
        self.simulation.grid.cells[0].cell_type = CellType.FREE
        reimported_adapter = CaSnapshotAdapter(run_id="reimported", time_step_s=0.5)
        second = reimported_adapter.capture(self.simulation)
        self.assertEqual("free", second["grid"]["cell_type"][0][0])

    def test_accepts_zero_based_person_id_and_rejects_negative_id(self) -> None:
        person = self.simulation.persons.pop(1)
        person.id = 0
        self.simulation.persons[0] = person
        snapshot = self.adapter.capture(self.simulation)
        self.assertIn(0, [person["person_id"] for person in snapshot["people"]])

        person = self.simulation.persons.pop(0)
        person.id = -1
        self.simulation.persons[-1] = person
        with self.assertRaisesRegex(SnapshotAdapterError, "non-negative integer"):
            self.adapter.capture(self.simulation)

    def test_rejects_unknown_relation(self) -> None:

        self.simulation = EvacEngineRuntimeAdapter(EvacEngine(build_base_scene()))
        self.simulation.config.relations = [Relation(1, 99)]
        with self.assertRaisesRegex(SnapshotAdapterError, "is not in people"):
            self.adapter.capture(self.simulation)


if __name__ == "__main__":
    unittest.main()
