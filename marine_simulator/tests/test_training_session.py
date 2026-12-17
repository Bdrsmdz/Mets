import json
import unittest
from unittest.mock import AsyncMock, patch

import sim_server as server


class TrainingSessionTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        server._load_modules()
        server._load_labs()
        server._load_exams()

    def setUp(self):
        self.run = server.TrainingSession()
        patcher = patch.object(server, "_ws_send", new_callable=AsyncMock)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    async def dispatch(self, run=None, **payload):
        self.send.reset_mock()
        payload["auth_token"] = server._WS_AUTH_TOKEN
        await server._dispatch(None, json.dumps(payload), run or self.run)
        return [call.args[1] for call in self.send.await_args_list]

    async def command(self, action, *args):
        return await self.dispatch(type="command", action=action, args=list(args))

    def tick(self, count=1):
        for _ in range(count):
            self.run.engine.tick()
            server._check_physics_alarms(self.run)
            server._run_timeline_events(self.run)

    async def start_practical(self, exam_id):
        messages = await self.dispatch(type="start_exam", exam_kind="practical", exam_id=exam_id)
        self.assertTrue(any(msg["type"] == "practical_exam_started" and msg["ok"] for msg in messages))
        self.tick()
        self.assertEqual((await self.dispatch(type="ack_alarm"))[-1]["type"], "alarm_ack")
        await self.command("identify_fault")

    async def finish_practical(self):
        await self.command("log_fault_entry")
        await self.command("notify_bridge")
        result = (await self.dispatch(type="submit_practical_exam"))[-1]["result"]
        self.assertEqual(result["result"], "PASS", result)
        self.assertEqual(result["score"], 100.0, result)

    async def test_boiler_practical(self):
        await self.start_practical("boiler_feed_response")
        await self.command("start_standby_pump")
        self.tick()
        await self.finish_practical()

    async def test_boiler_flame_failure_requires_completed_purge(self):
        await self.dispatch(type="select_lab", lab_id="boiler")
        await self.dispatch(type="inject_fault", scenario_id="boiler_flame_failure")
        self.tick()
        await self.dispatch(type="ack_alarm")
        await self.command("identify_fault")
        await self.command("secure_fuel")
        await self.command("purge_furnace")
        await self.command("relight_burner")
        boiler = self.run.modules["boiler"]
        self.assertFalse(boiler.get_state()["flame_on"])
        self.tick(29)
        self.assertEqual(boiler.get_state()["procedure"]["active_step"], "PURGE_FURNACE")
        self.tick()
        self.assertEqual(boiler.get_state()["procedure"]["active_step"], "RELIGHT_BURNER")
        await self.command("relight_burner")
        self.assertTrue(boiler.get_state()["flame_on"])

    async def test_cooling_practical(self):
        await self.start_practical("cooling_pump_trip_response")
        await self.command("start_pump", "P1")
        self.assertEqual(self.run.modules["cooling_system"].get_state()["p1_stage"], "tripped")
        await self.command("start_pump", "P2")
        await self.command("reset_pump_trip")
        self.tick(180)
        await self.finish_practical()

    async def test_dg_practical(self):
        await self.start_practical("dg_blackout_recovery")
        self.assertFalse(self.run.engine.power_available)
        await self.command("start_dg", 2)
        await self.command("sync_dg2")
        state = self.run.modules["diesel_generator"].get_state()
        self.assertEqual(state["procedure"]["active_step"], "SYNC_DG2")
        self.tick(30)
        await self.command("sync_dg2")
        await self.command("close_breaker", 2)
        await self.command("transfer_load")
        await self.command("open_breaker", 1)
        self.tick(50)
        self.assertTrue(self.run.engine.power_available)
        await self.finish_practical()

    async def test_fuel_separator_practical(self):
        await self.start_practical("fuel_separator_sludge_response")
        self.tick(10)
        state = self.run.modules["fuel_separator"].get_state()
        self.assertFalse(next(s["done"] for s in state["procedure"]["steps"] if s["step_id"] == "VERIFY_FUEL"))
        await self.command("discharge_sludge")
        self.tick()
        await self.finish_practical()

    async def test_fresh_water_practical(self):
        await self.start_practical("fwg_tube_leak_response")
        self.tick(8)
        await self.command("stop_production")
        await self.command("check_tubes")
        await self.command("start_production")
        self.tick(60)
        await self.finish_practical()

    async def test_theory_submission_uses_live_deadline(self):
        exam_id, exam = next(iter(server._theory_exams.items()))
        messages = await self.dispatch(type="start_exam", exam_kind="theory", exam_id=exam_id)
        questions = messages[-1]["exam"]["questions"]
        self.assertEqual(len(questions), len(exam["questions"]))
        self.assertTrue(all("correct_option" not in q for q in questions))
        answers = {q["id"]: q["correct_option"] for q in exam["questions"]}
        result = (await self.dispatch(type="submit_theory_exam", answers=answers))[-1]["result"]
        self.assertEqual(result["result"], "PASS")
        await self.dispatch(type="start_exam", exam_kind="theory", exam_id=exam_id)
        self.run.exam["deadline_monotonic"] = 0
        result = (await self.dispatch(type="submit_theory_exam", answers=answers))[-1]["result"]
        self.assertEqual(result["result"], "FAIL")
        self.assertIn("timeout", {mistake["type"] for mistake in result["mistakes"]})

    async def test_two_tabs_have_independent_training_attempts(self):
        await self.start_practical("boiler_feed_response")
        second = server.TrainingSession()
        await self.dispatch(second, type="select_lab", lab_id="boiler")
        await self.dispatch(second, type="inject_fault", scenario_id="boiler_high_demand")
        self.assertEqual(second.modules["boiler"].get_state()["scenario_id"], "boiler_high_demand")
        self.assertEqual(self.run.modules["boiler"].get_state()["scenario_id"], "boiler_feed_pump_failure")
        await self.dispatch(second, type="reset")
        self.assertEqual(self.run.exam["exam_id"], "boiler_feed_response")
        for command in (
            {"type": "reset"},
            {"type": "inject_fault", "scenario_id": "boiler_high_demand"},
            {"type": "set_mode", "mode": "guided"},
            {"type": "select_lab", "lab_id": "refrigeration"},
        ):
            self.assertEqual((await self.dispatch(**command))[-1]["type"], "error")
        self.assertEqual(self.run.mode, "exam")
        self.assertEqual(self.run.lab, "boiler")

    async def test_early_submission_after_hard_fail_fails_without_procedure_report(self):
        await self.start_practical("boiler_feed_response")
        await self.command("start_standby_pump")
        self.tick()
        await self.command("log_fault_entry")
        module = self.run.modules["boiler"]
        module._procedure.trigger_hard_fail("TEST_CRITICAL_LIMIT")
        self.assertIsNone(module.get_state()["procedure"]["report"])
        result = (await self.dispatch(type="submit_practical_exam"))[-1]["result"]
        self.assertGreaterEqual(result["score"], 75)
        self.assertEqual(result["result"], "FAIL")
        self.assertIn("hard_fail", {mistake["type"] for mistake in result["mistakes"]})
        self.assertIsNone(self.run.exam)

    async def test_controls_and_alarms_are_validated(self):
        await self.dispatch(type="select_lab", lab_id="cooling_system")
        self.assertEqual((await self.dispatch(type="ack_alarm", alarm_id="not-active"))[-1]["type"], "error")
        self.assertEqual((await self.command("start_pump", "P3"))[-1]["type"], "error")
        self.assertEqual((await self.command("set_power_available", True))[-1]["type"], "error")
        await self.dispatch(type="inject_fault", scenario_id="csf_pump_trip")
        self.tick()
        self.assertTrue(any(a["alarm_id"] == "CSF_PUMP_TRIP" for a in self.run.alarms))
        self.assertEqual((await self.dispatch(type="ack_alarm", alarm_id="CSF_PUMP_TRIP"))[-1]["type"], "alarm_ack")
        self.assertEqual((await self.dispatch(type="ack_alarm", alarm_id="CSF_PUMP_TRIP"))[-1]["type"], "error")

    async def test_recirculation_stays_selected_after_clean_readings(self):
        await self.dispatch(type="select_lab", lab_id="oily_water_separator")
        await self.command("switch_recirculate")
        self.tick(25)
        state = self.run.modules["oily_water_separator"].get_state()
        self.assertLess(state["oil_content_ppm"], 15)
        self.assertFalse(state["three_way_valve_overboard"])

    async def test_all_faults_remain_serializable_and_all_controls_exist(self):
        for mid, module in self.run.modules.items():
            for action in server.MODULE_ACTIONS[mid] | server.COMMON_ACTIONS:
                self.assertTrue(callable(getattr(module, action, None)), (mid, action))
            for scenario in module.get_scenario_list():
                with self.subTest(module=mid, scenario=scenario["id"]):
                    self.run.reset_lab(mid)
                    self.assertTrue(self.run.inject_fault(mid, scenario["id"]))
                    for _ in range(60):
                        module.step()
                        json.dumps(module.get_state(), allow_nan=False)
