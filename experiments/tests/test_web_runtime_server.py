from __future__ import annotations

import base64
import csv
import json
import io
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from PIL import Image, ImageDraw

from experiments import web_runtime_server as web_runtime_server_module
from experiments.web_runtime_server import (
    DWebRuntimeServer,
    RuntimeRequestHandler,
    _control_runtime_config,
    _optional_physical_cell_size,
    _playback_step_count,
    _termination_state,
)


class WebRuntimeServerTests(unittest.TestCase):
    def test_termination_state_distinguishes_completion_and_max_steps(self) -> None:
        all_evacuated = _termination_state(
            {"step": 9, "people": [{"evacuated": True}, {"evacuated": True}]},
            finished=True,
            max_steps=500,
        )
        self.assertEqual("all_evacuated", all_evacuated["reason"])

        accounted = _termination_state(
            {
                "step": 9,
                "people": [
                    {"evacuated": True},
                    {"evacuated": False, "is_dead": True},
                ],
            },
            finished=True,
            max_steps=500,
        )
        self.assertEqual("all_evacuated_or_dead", accounted["reason"])
        self.assertEqual(1, accounted["dead_count"])

        capped = _termination_state(
            {
                "step": 500,
                "people": [
                    {"evacuated": True},
                    {"evacuated": False, "is_dead": True},
                    {"evacuated": False, "is_dead": False},
                ],
            },
            finished=True,
            max_steps=500,
        )
        self.assertEqual("max_steps_reached", capped["reason"])
        self.assertEqual(1, capped["unfinished_count"])

    def test_platform_physical_cell_size_is_fixed_and_validated(self) -> None:
        self.assertEqual(0.5, _optional_physical_cell_size(None))
        self.assertEqual(0.5, _optional_physical_cell_size(""))
        self.assertEqual(0.5, _optional_physical_cell_size(0.5))
        with self.assertRaisesRegex(Exception, "fixed at 0.5"):
            _optional_physical_cell_size(0.4)

    def test_enhanced_web_runtime_enables_documented_source_smoke_semantics(self) -> None:
        self.assertTrue(_control_runtime_config({})["web_mode"])

    def test_guide_control_and_playback_batch_inputs_are_validated(self) -> None:
        self.assertFalse(_control_runtime_config({})["guide_enabled"])
        self.assertTrue(
            _control_runtime_config({"guide_enabled": True})["guide_enabled"]
        )
        with self.assertRaisesRegex(Exception, "guide_enabled"):
            _control_runtime_config({"guide_enabled": 1})
        self.assertEqual(1, _playback_step_count(None))
        self.assertEqual(4, _playback_step_count(4))
        for invalid in (0, 17, True, 1.5):
            with self.assertRaisesRegex(Exception, "steps"):
                _playback_step_count(invalid)

    def test_academic_cache_key_tracks_run_step_and_contract(self) -> None:
        base = {
            "run_id": "run_01",
            "step": 10,
            "analysis_contract": {"sampling_window_s": {"value": 4.5}},
        }
        key = RuntimeRequestHandler._academic_cache_key(base)
        self.assertEqual(
            key,
            RuntimeRequestHandler._academic_cache_key(dict(base)),
        )
        self.assertNotEqual(
            key,
            RuntimeRequestHandler._academic_cache_key({**base, "step": 11}),
        )
        self.assertNotEqual(
            key,
            RuntimeRequestHandler._academic_cache_key(
                {
                    **base,
                    "analysis_contract": {"sampling_window_s": {"value": 5.0}},
                }
            ),
        )

    def test_information_mode_selects_real_c_alarm_broadcast_policy(self) -> None:
        broadcast = _control_runtime_config({"information_mode": "broadcast"})
        local = _control_runtime_config({"information_mode": "local"})
        self.assertTrue(broadcast["alarm_enabled"])
        self.assertFalse(local["alarm_enabled"])
        self.assertEqual("local", local["information_mode"])
        with self.assertRaisesRegex(Exception, "information_mode"):
            _control_runtime_config({"information_mode": "invalid"})

    def _write_inputs(self, root: Path) -> tuple[Path, Path]:
        width, height = 8, 5
        cells = []
        for y in range(height):
            for x in range(width):
                cell_type = "free"
                if x in (0, width - 1) or y in (0, height - 1):
                    cell_type = "wall"
                if (x, y) == (width - 1, 2):
                    cell_type = "exit"
                if (x, y) == (2, 2):
                    cell_type = "smoke_source"
                cells.append({"x": x, "y": y, "type": cell_type})
        map_path = root / "map.json"
        map_path.write_text(
            json.dumps({"name": "d_test_map", "width": width, "height": height, "cell_size": 0.5, "cells": cells}),
            encoding="utf-8",
        )
        population_path = root / "output_people.json"
        population_path.write_text(
            json.dumps(
                {
                    "persons": [
                        {"id": 0, "x": 2, "y": 3, "profile": "student"},
                        {"id": 1, "x": 3, "y": 3, "profile": "student"},
                    ],
                    "relations": [
                        {
                            "from": 0,
                            "to": 1,
                            "relation_type": "classmate",
                            "strength": 0.6,
                            "trust": 0.7,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return map_path, population_path

    def test_local_session_returns_real_b_snapshot(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, population_path = self._write_inputs(Path(raw))
                initial_response = post(
                    "/api/session",
                    {
                        "map_file": {"name": map_path.name, "text": map_path.read_text(encoding="utf-8")},
                        "population_file": {
                            "name": population_path.name,
                            "text": population_path.read_text(encoding="utf-8"),
                        },
                        "max_steps": 8,
                        "random_seed": 17,
                        "time_step_s": 0.25,
                        "analysis_mesh_size_m": 2.0,
                        "sampling_window_s": 2.5,
                        "roi_radius_m": 4.0,
                    },
                )
                initial = initial_response["snapshot"]
                self.assertEqual(
                    {
                        "random_seed": 17,
                        "time_step_s": 0.25,
                        "max_steps": 8,
                        "physical_cell_size_m": 0.5,
                        "physical_scale_kind": "platform_simulation_assumption",
                    },
                    initial_response["runtime_parameters"],
                )
                self.assertEqual(
                    0.5,
                    initial["analysis_contract"]["physical_scale"]["value"],
                )
                self.assertEqual(
                    0.5,
                    initial["grid"]["physical_cell_size_m"],
                )
                self.assertEqual(
                    "platform_simulation_assumption",
                    initial["analysis_contract"]["physical_scale"]["source"],
                )
                self.assertEqual(
                    2.0,
                    initial["analysis_contract"]["congestion_level"]["analysis_mesh_size_m"]["value"],
                )
                self.assertEqual(2.5, initial["analysis_contract"]["sampling_window_s"]["value"])
                self.assertEqual(4.0, initial["analysis_contract"]["congestion_level"]["roi"]["radius_m"]["value"])
                self.assertEqual(17, initial["random_seed"])
                self.assertEqual(0.25, initial["time_step"])
                self.assertEqual(2, len(initial["people"]))
                self.assertFalse(initial["c_runtime"]["guide_enabled"])
                self.assertEqual(
                    "场景地图 + 人员数据 + 疏散仿真引擎",
                    initial["adapter_meta"]["input_mode"],
                )
                guide_response = post("/api/session/guide", {"enabled": True})
                self.assertTrue(guide_response["guide_enabled"])
                stepped_response = post("/api/session/step", {})
                stepped = stepped_response["snapshot"]
                self.assertEqual(1, stepped["step"])
                self.assertTrue(stepped["c_runtime"]["guide_enabled"])
                self.assertEqual(0.25, stepped["time_s"])
                smoke_field = stepped["fields"]["smoke_field"]
                self.assertGreater(max(max(row) for row in smoke_field), 0.0)
                self.assertIn(
                    {"x": 2, "y": 2, "intensity": 1.0},
                    stepped["fields"]["smoke_sources"],
                )
                self.assertGreaterEqual(
                    stepped_response["diagnostics"]["request_processing_ms"], 0
                )
                self.assertGreaterEqual(stepped_response["diagnostics"]["runtime_step_ms"], 0)
                self.assertEqual(0.0, stepped_response["diagnostics"]["artifact_write_ms"])
                self.assertEqual(
                    ["grid", "relations"],
                    stepped_response["static_fields_omitted"],
                )
                # Payload size is intentionally not measured by serializing the
                # full snapshot a second time on every live step.
                self.assertEqual(0, stepped_response["diagnostics"]["payload_bytes"])
                self.assertEqual(1, stepped_response["steps_advanced"])
                self.assertEqual(1, stepped_response["diagnostics"]["requested_steps"])
                self.assertIn("termination", stepped_response)
                self.assertEqual("running", stepped_response["termination"]["reason"])
                self.assertTrue(Path(stepped_response["output_dir"], "final_frame.png").is_file())
                with urlopen(base_url + "/api/session/metrics", timeout=10) as response:
                    metrics = json.loads(response.read().decode("utf-8"))
                self.assertTrue(metrics["ok"])
                self.assertNotIn("academic_crowd_fields", metrics)
                with urlopen(base_url + "/api/session/analysis-base", timeout=10) as response:
                    base_analysis = json.loads(response.read().decode("utf-8"))
                self.assertTrue(base_analysis["ok"])
                self.assertIn("evacuation_curve_svg", base_analysis)
                self.assertIn("occupancy_heatmap_svg", base_analysis)
                self.assertNotIn("academic_crowd_fields", base_analysis)
                with urlopen(base_url + "/api/session/academic-analysis", timeout=10) as response:
                    academic_analysis = json.loads(response.read().decode("utf-8"))
                self.assertTrue(academic_analysis["ok"])
                self.assertFalse(academic_analysis["cache_hit"])
                self.assertEqual(
                    "available",
                    academic_analysis["academic_crowd_fields"]["status"],
                )
                with urlopen(base_url + "/api/session/academic-analysis", timeout=10) as response:
                    cached_academic = json.loads(response.read().decode("utf-8"))
                self.assertTrue(cached_academic["cache_hit"])
                with urlopen(base_url + "/api/session/analysis", timeout=10) as response:
                    analysis = json.loads(response.read().decode("utf-8"))
                self.assertTrue(analysis["ok"])
                self.assertIn("evacuation_curve_svg", analysis)
                self.assertIn("occupancy_heatmap_svg", analysis)
                self.assertGreaterEqual(analysis["diagnostics"]["analysis_compute_ms"], 0)
                self.assertGreater(analysis["diagnostics"]["analysis_response_bytes"], 0)
                self.assertIn("累计占用热力图", analysis["occupancy_heatmap_svg"])
                academic = analysis["academic_crowd_fields"]
                self.assertEqual("available", academic["status"])
                self.assertIn("density_persons_m2", academic["records"][0])
                self.assertIn("cl_m_inv", academic["records"][0])
                self.assertIn("cn", academic["records"][0])
                self.assertIn("crowd_danger_persons_m3", academic["records"][0])
                self.assertEqual("NA", analysis["week6_metrics"]["total_evacuation_time_s"])
                self.assertEqual("NA", analysis["week6_metrics"]["exit_distribution"])
                with urlopen(base_url + "/api/experiments", timeout=10) as response:
                    history = json.loads(response.read().decode("utf-8"))
                self.assertTrue(history["ok"])
                matching = next(item for item in history["experiments"] if item["experiment_id"] == initial["run_id"])
                with urlopen(base_url + "/api/experiments/" + matching["id"], timeout=10) as response:
                    detail = json.loads(response.read().decode("utf-8"))
                self.assertTrue(detail["ok"])
                self.assertEqual(initial["run_id"], detail["experiment"]["summary"]["experiment_id"])
                with urlopen(base_url + "/api/session/layers", timeout=10) as response:
                    layers = json.loads(response.read().decode("utf-8"))
                self.assertTrue(layers["ok"])
                self.assertEqual("people_log.csv", layers["layers"]["source"])
                self.assertNotIn("evacuation_curve_svg", layers)
                self.assertNotIn("academic_crowd_fields", layers)
                with patch(
                    "experiments.result_package.academic_crowd_fields",
                    side_effect=AssertionError("ZIP should reuse cached academic analysis"),
                ):
                    with urlopen(base_url + "/api/session/export", timeout=10) as response:
                        self.assertEqual("application/zip", response.headers.get_content_type())
                        package = zipfile.ZipFile(io.BytesIO(response.read()))
                names = set(package.namelist())
                prefix = initial["run_id"] + "/"
                self.assertIn(prefix + "people_log.csv", names)
                self.assertIn(prefix + "event_log.csv", names)
                self.assertIn(prefix + "metrics.csv", names)
                self.assertIn(prefix + "evacuation_curve.svg", names)
                self.assertIn(prefix + "occupancy_heatmap.svg", names)
                self.assertIn(prefix + "week6_metrics.json", names)
                self.assertIn(prefix + "week6_metrics_summary.csv", names)
                self.assertIn(prefix + "关键参数记录.xlsx", names)
                self.assertIn(prefix + "inputs/map_file.json", names)
                self.assertIn(prefix + "inputs/population_file.json", names)
                packaged_people = list(
                    csv.DictReader(
                        io.StringIO(
                            package.read(prefix + "people_log.csv").decode("utf-8")
                        )
                    )
                )
                self.assertEqual(4, len(packaged_people))
                self.assertEqual({"0", "1"}, {row["step"] for row in packaged_people})
                entered_analysis = threading.Event()
                release_analysis = threading.Event()
                original_analysis = web_runtime_server_module.build_runtime_analysis
                analysis_result: dict[str, object] = {}

                def slow_analysis(**kwargs):
                    if kwargs.get("include_academic"):
                        entered_analysis.set()
                        release_analysis.wait(timeout=5)
                    return original_analysis(**kwargs)

                def request_analysis() -> None:
                    try:
                        with urlopen(base_url + "/api/session/analysis", timeout=10) as response:
                            analysis_result["status"] = response.status
                    except Exception as exc:  # pragma: no cover - surfaced below
                        analysis_result["error"] = repr(exc)

                with patch.object(
                    web_runtime_server_module,
                    "build_runtime_analysis",
                    side_effect=slow_analysis,
                ):
                    analysis_thread = threading.Thread(target=request_analysis)
                    analysis_thread.start()
                    self.assertTrue(entered_analysis.wait(timeout=2))
                    started = time.perf_counter()
                    try:
                        with urlopen(base_url + "/api/session/lambda.csv", timeout=1.5) as response:
                            csv_payload = response.read()
                            self.assertEqual("text/csv", response.headers.get_content_type())
                        self.assertLess(time.perf_counter() - started, 1.25)
                        with urlopen(base_url + "/api/session/export", timeout=5) as response:
                            concurrent_zip = zipfile.ZipFile(io.BytesIO(response.read()))
                        self.assertIn(
                            initial["run_id"] + "/metadata.json",
                            concurrent_zip.namelist(),
                        )
                    finally:
                        release_analysis.set()
                    analysis_thread.join(timeout=5)
                self.assertFalse(analysis_thread.is_alive())
                self.assertEqual(200, analysis_result.get("status"))
                self.assertNotIn("error", analysis_result)
                lambda_row = next(
                    csv.DictReader(io.StringIO(csv_payload.decode("utf-8-sig")))
                )
                self.assertEqual("2", lambda_row["N"])
                self.assertEqual("NA", lambda_row["lambda"])
                self.assertEqual("not_requested", lambda_row["status"])
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_fast_step_batch_returns_latest_state_and_logs_every_step(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, population_path = self._write_inputs(Path(raw))
                initial = post(
                    "/api/session",
                    {
                        "map_file": {
                            "name": map_path.name,
                            "text": map_path.read_text(encoding="utf-8"),
                        },
                        "population_file": {
                            "name": population_path.name,
                            "text": population_path.read_text(encoding="utf-8"),
                        },
                        "max_steps": 5,
                        "random_seed": 17,
                        "time_step_s": 0.25,
                        "guide_enabled": True,
                    },
                )
                self.assertTrue(initial["snapshot"]["c_runtime"]["guide_enabled"])
                batched = post("/api/session/step", {"steps": 3})
                self.assertEqual(3, batched["snapshot"]["step"])
                self.assertEqual(3, batched["steps_advanced"])
                self.assertEqual(3, batched["diagnostics"]["requested_steps"])
                self.assertEqual(
                    2,
                    batched["diagnostics"]["intermediate_responses_omitted"],
                )
                self.assertNotIn("grid", batched["snapshot"])
                final_batch = post("/api/session/step", {"steps": 4})
                self.assertTrue(final_batch["finished"])
                self.assertEqual(5, final_batch["snapshot"]["step"])
                self.assertEqual(2, final_batch["steps_advanced"])
                self.assertEqual(
                    "max_steps_reached", final_batch["termination"]["reason"]
                )
                with Path(batched["output_dir"], "people_log.csv").open(
                    encoding="utf-8"
                ) as stream:
                    rows = list(csv.DictReader(stream))
                self.assertEqual(12, len(rows))
                self.assertEqual(
                    {"0", "1", "2", "3", "4", "5"},
                    {row["step"] for row in rows},
                )
                self.assertEqual(
                    "disabled; D reads the authoritative B smoke_matrix",
                    initial["snapshot"]["adapter_meta"]["cell_smoke_projection"],
                )
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_lambda_zero_and_point_four_reach_b_snapshot_and_csv(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, population_path = self._write_inputs(Path(raw))
                with urlopen(base_url + "/api/capabilities", timeout=15) as response:
                    capabilities = json.loads(response.read().decode("utf-8"))
                self.assertEqual("supported", capabilities["lambda_experiment"]["status"])
                initial_positions = None
                for lambda_value in (0.0, 0.4):
                    initial = post(
                        "/api/session",
                        {
                            "map_file": {"name": map_path.name, "text": map_path.read_text(encoding="utf-8")},
                            "population_file": {"name": population_path.name, "text": population_path.read_text(encoding="utf-8")},
                            "lambda_experiment": True,
                            "panic_to_risk_gain": lambda_value,
                            "random_seed": 42,
                            "max_steps": 5,
                            "time_step_s": 0.5,
                            "physical_cell_size_m": 0.5,
                        },
                    )
                    engine = server.session.runner.simulation._engine
                    self.assertEqual(lambda_value, engine.movement.panic.panic_to_risk_gain)
                    self.assertEqual(3.0, engine.movement.panic.risk_feedback_cap)
                    self.assertEqual(0.5, engine.movement.exit_choice.exit_pressure_gain)
                    positions = [(p["person_id"], p["x"], p["y"]) for p in initial["snapshot"]["people"]]
                    if initial_positions is None:
                        initial_positions = positions
                    else:
                        self.assertEqual(initial_positions, positions)
                    stepped = post("/api/session/step", {})["snapshot"]
                    self.assertEqual(lambda_value, stepped["experiment_config"]["lambda"])
                    self.assertEqual("supported", stepped["capabilities"]["lambda_experiment"]["status"])
                    self.assertIn("switch_counts", stepped["metrics"])
                    self.assertEqual("available", stepped["exit_universe"]["status"])
                    with urlopen(base_url + "/api/session/lambda.csv", timeout=15) as response:
                        row = next(csv.DictReader(io.StringIO(response.read().decode("utf-8-sig"))))
                    self.assertEqual(str(lambda_value), row["lambda"])
                    self.assertEqual(str(stepped["metrics"]["switch_total"]), row["switch_total"])
                normal = post(
                    "/api/session",
                    {
                        "map_file": {"name": map_path.name, "text": map_path.read_text(encoding="utf-8")},
                        "population_file": {"name": population_path.name, "text": population_path.read_text(encoding="utf-8")},
                        "random_seed": 42,
                        "max_steps": 5,
                        "time_step_s": 0.5,
                        "physical_cell_size_m": 0.5,
                    },
                )
                normal_engine = server.session.runner.simulation._engine
                self.assertIsNone(normal["snapshot"]["experiment_config"]["lambda"])
                self.assertEqual(0.0, normal_engine.movement.panic.panic_to_risk_gain)
                self.assertEqual(0.0, normal_engine.movement.exit_choice.exit_pressure_gain)
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_map_preview_uses_a_grid_before_session_start(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, _ = self._write_inputs(Path(raw))
                preview = post(
                    "/api/map/preview",
                    {
                        "map_file": {
                            "name": map_path.name,
                            "text": map_path.read_text(encoding="utf-8"),
                        }
                    },
                )
                grid = preview["snapshot"]["grid"]
                self.assertEqual(8, grid["width"])
                self.assertEqual(5, grid["height"])
                self.assertEqual("wall", grid["cell_type"][0][0])
                self.assertEqual("exit", grid["cell_type"][2][7])
                self.assertEqual("A JSON/CSV/PNG loader -> Grid", preview["map_meta"]["loader"])
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_generated_people_use_a_spawn_area_before_runtime_start(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(base_url + route, data=json.dumps(body).encode("utf-8"), headers={"Content-Type": "application/json"})
            with urlopen(request, timeout=15) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, _ = self._write_inputs(Path(raw))
                map_data = json.loads(map_path.read_text(encoding="utf-8"))
                # An isolated FREE cell on the exterior must be excluded by A's mask.
                next(cell for cell in map_data["cells"] if (cell["x"], cell["y"]) == (0, 0))["type"] = "free"
                initial = post("/api/session/generate-people", {
                    "map_data": map_data,
                    "scene_config": {
                        "total_persons": 4, "random_seed": 42, "relation_intensity": 0.6,
                        "initial_informed_ratio": 0.15, "alarm_enabled": True,
                        "profile_ratios": {"student": 0.75, "teacher": 0.25},
                    },
                    "random_seed": 42, "time_step_s": 0.25, "max_steps": 8,
                })
                self.assertEqual(4, initial["initialization"]["person_count"])
                self.assertEqual("map_import.spawn_area.generate_spawn_mask", initial["initialization"]["spawn_area"]["source"])
                # The real Enhanced endpoint must opt into C's documented
                # source/smoke semantics; otherwise smoke-driven information
                # and, consequently, B's smoke-aware movement are difficult
                # to observe in the Web Runtime.
                self.assertTrue(initial["snapshot"]["c_runtime"]["web_smoke_semantics"])
                positions = {(person["x"], person["y"]) for person in initial["snapshot"]["people"]}
                self.assertEqual(4, len(positions))
                self.assertNotIn((0, 0), positions)
                stepped = post("/api/session/step", {})
                self.assertEqual(1, stepped["snapshot"]["step"])
                self.assertTrue(stepped["snapshot"]["c_runtime"]["web_smoke_semantics"])
                self.assertGreater(
                    max(max(row) for row in stepped["snapshot"]["fields"]["smoke_field"]),
                    0.0,
                )
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_edited_map_data_flows_to_preview_auto_positioning_and_runtime(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                map_path, population_path = self._write_inputs(Path(raw))
                edited_map = json.loads(map_path.read_text(encoding="utf-8"))
                for cell in edited_map["cells"]:
                    if (cell["x"], cell["y"]) == (1, 1):
                        cell["type"] = "wall"
                edited_map["editor_marker"] = "kept-through-session"
                preview = post("/api/map/preview-data", {"map_data": edited_map, "source_name": "edited.json"})
                self.assertEqual("wall", preview["snapshot"]["grid"]["cell_type"][1][1])

                initial = post(
                    "/api/session/auto-position",
                    {
                        "map_data": edited_map,
                        "population_file": {
                            "name": population_path.name,
                            "text": population_path.read_text(encoding="utf-8"),
                        },
                        "random_seed": 44,
                        "time_step_s": 0.25,
                        "max_steps": 8,
                    },
                )
                self.assertEqual(2, initial["auto_positioning"]["person_count"])
                self.assertEqual(44, initial["auto_positioning"]["random_seed"])
                self.assertEqual(
                    "platform_simulation_assumption",
                    initial["snapshot"]["analysis_contract"]["physical_scale"]["source"],
                )
                self.assertEqual(
                    0.5,
                    initial["snapshot"]["analysis_contract"]["physical_scale"]["value"],
                )
                self.assertEqual("wall", initial["snapshot"]["grid"]["cell_type"][1][1])
                saved_map = json.loads(server.session.input_files["map"].read_text(encoding="utf-8"))
                self.assertEqual("kept-through-session", saved_map["editor_marker"])
                self.assertTrue(server.session.input_files["map"].name == "current_map.json")
                stepped = post("/api/session/step", {})
                self.assertGreater(max(max(row) for row in stepped["snapshot"]["fields"]["smoke_field"]), 0.0)
        finally:
            try:
                post("/api/session/close", {})
            finally:
                server.shutdown()
                server.close_session()
                server.server_close()
                worker.join(timeout=5)

    def test_standard_template_preview_uses_a_loader_grid(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        request = Request(
            base_url + "/api/template/preview",
            data=json.dumps({"template_id": "classroom"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urlopen(request, timeout=10) as response:
                preview = json.loads(response.read().decode("utf-8"))
            self.assertEqual("classroom", preview["map_meta"]["template_id"])
            self.assertEqual(20, preview["snapshot"]["grid"]["width"])
            self.assertEqual(12, preview["snapshot"]["grid"]["height"])
            self.assertEqual("A standard template JSON -> Grid", preview["map_meta"]["loader"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

    def test_standard_template_explains_population_coordinate_mismatch(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        people_path = Path.cwd() / "control" / "output_people_position.json"
        request = Request(
            base_url + "/api/session/template",
            data=json.dumps(
                {
                    "template_id": "classroom",
                    "population_file": {
                        "name": people_path.name,
                        "text": people_path.read_text(encoding="utf-8"),
                    },
                }
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with self.assertRaises(HTTPError) as captured:
                urlopen(request, timeout=10)
            error = json.loads(captured.exception.read().decode("utf-8"))
            self.assertIn("人员文件与 A 模板 classroom 的尺寸不匹配", error["error"])
        finally:
            server.shutdown()
            server.close_session()
            server.server_close()
            worker.join(timeout=5)

    def test_png_preview_uses_ascii_runtime_temp_path(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"

        def post(route: str, body: dict[str, object]) -> dict[str, object]:
            request = Request(
                base_url + route,
                data=json.dumps(body).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode("utf-8"))

        try:
            with tempfile.TemporaryDirectory() as raw:
                image_path = Path(raw) / "map.png"
                image = Image.new("L", (200, 200), color=0)
                ImageDraw.Draw(image).rectangle((0, 0, 199, 199), outline=255, width=10)
                image.save(image_path)
                preview = post(
                    "/api/map/preview",
                    {
                        "map_file": {
                            "name": image_path.name,
                            "base64": base64.b64encode(image_path.read_bytes()).decode("ascii"),
                        }
                    },
                )
                grid = preview["snapshot"]["grid"]
                self.assertEqual(20, grid["width"])
                self.assertEqual(20, grid["height"])
                self.assertEqual(76, preview["map_meta"]["cell_counts"]["wall"])
                self.assertEqual(324, preview["map_meta"]["cell_counts"]["free"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

    def test_jpeg_preview_accepts_a_supported_image_format(self) -> None:
        server = DWebRuntimeServer(("127.0.0.1", 0), RuntimeRequestHandler, root=Path.cwd())
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base_url = f"http://127.0.0.1:{server.server_port}"
        try:
            with tempfile.TemporaryDirectory() as raw:
                image_path = Path(raw) / "教室地图.jpg"
                image = Image.new("L", (200, 200), color=0)
                ImageDraw.Draw(image).rectangle((0, 0, 199, 199), outline=255, width=10)
                image.save(image_path, quality=95)
                request = Request(
                    base_url + "/api/map/preview",
                    data=json.dumps({
                        "map_file": {
                            "name": image_path.name,
                            "base64": base64.b64encode(image_path.read_bytes()).decode("ascii"),
                        }
                    }).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
                with urlopen(request, timeout=10) as response:
                    preview = json.loads(response.read().decode("utf-8"))
                self.assertEqual((20, 20), (preview["map_meta"]["width"], preview["map_meta"]["height"]))
                counts = preview["map_meta"]["cell_counts"]
                self.assertEqual(400, sum(counts.values()))
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
