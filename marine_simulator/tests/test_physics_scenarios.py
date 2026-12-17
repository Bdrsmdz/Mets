import json
import unittest
from unittest.mock import AsyncMock, patch

import sim_server as server


OPERATOR_STEPS = {
    "IDENTIFY_FAULT": ("identify_fault",),
    "LOG_FAULT": ("log_fault_entry",),
    "NOTIFY_BRIDGE": ("notify_bridge",),
    "STOP_DISCHARGE": ("switch_recirculate",),
    "SWITCH_RECIRC": ("switch_recirculate",),
    "CLEAN_SEPARATOR": ("clean_separator",),
    "RESTART_SYSTEM": ("start_separator",),
    "SECURE_FUEL": ("secure_fuel",),
    "PURGE_FURNACE": ("purge_furnace",),
    "RELIGHT_BURNER": ("relight_burner",),
    "START_STANDBY_PUMP": ("start_standby_pump",),
    "INCREASE_FIRING": ("increase_firing",),
    "STOP_PRODUCTION": ("stop_production",),
    "RESTORE_EJECTOR": ("restore_ejector",),
    "CHECK_TUBES": ("check_tubes",),
    "INCREASE_JW": ("increase_jw_temp",),
    "RESTART_PRODUCTION": ("start_production",),
    "STOP_COMPRESSOR": ("stop_compressor",),
    "ISOLATE_LEAK": ("isolate_leak",),
    "CHECK_CONDENSER": ("check_condenser",),
    "INCREASE_COOLING": ("increase_cooling",),
    "RESTART_COMPRESSOR": ("start_compressor",),
    "RECHARGE_AIR": ("recharge_air",),
    "REDUCE_DEMAND": ("reduce_demand",),
    "START_DG2": ("start_dg", 2),
    "SYNC_DG2": ("sync_dg2",),
    "CLOSE_CB2": ("close_breaker", 2),
    "TRANSFER_LOAD": ("transfer_load",),
    "OPEN_CB1": ("open_breaker", 1),
    "SWITCH_STANDBY": ("switch_standby",),
    "DISCHARGE_SLUDGE": ("discharge_sludge",),
    "SWITCH_MANUAL": ("switch_manual",),
    "VERIFY_RUDDER": ("set_rudder_order", 15),
    "BYPASS_VISCOMETER": ("bypass_viscometer",),
    "CLEAN_HX": ("clean_hx",),
    "RESET_TRIP": ("reset_pump_trip", "P1"),
}


class PhysicsScenarioTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        server._load_modules()
        server._load_labs()

    def setUp(self):
        self.run = server.TrainingSession()
        patcher = patch.object(server, "_ws_send", new_callable=AsyncMock)
        self.send = patcher.start()
        self.addCleanup(patcher.stop)

    def begin(self, laboratory, scenario=None):
        self.run = server.TrainingSession()
        self.run.reset_lab(laboratory)
        self.module = self.run.modules[laboratory]
        if scenario:
            self.assertTrue(self.run.inject_fault(laboratory, scenario))

    def ticks(self, duration=1):
        for _ in range(duration):
            self.run.engine.tick()
            server._check_physics_alarms(self.run)

    async def command(self, action, *args):
        self.send.reset_mock()
        await server._dispatch(None, json.dumps({
            "type": "command", "action": action, "args": args, "auth_token": server._WS_AUTH_TOKEN,
        }), self.run)
        return [call.args[1] for call in self.send.await_args_list if call.args[1]["type"] == "error"]

    def until(self, predicate, limit):
        for _ in range(limit):
            self.ticks()
            if predicate():
                return
        self.fail(f"Condition not met in {limit} simulation ticks: {self.module.get_state()}")

    def procedure(self):
        return self.module.get_state()["procedure"]

    async def test_every_scenario_can_reach_a_complete_score(self):
        for lab, definition in server._lab_defs.items():
            for scenario in definition["scenarios"]:
                with self.subTest(lab=lab, scenario=scenario["id"]):
                    self.begin(lab, scenario["id"])
                    self.until(lambda: any(mid == lab for mid, _ in self.run.active_alarms), 130)
                    self.assertEqual(await self.command("acknowledge_alarm"), [])
                    for expected in scenario["steps"][1:]:
                        step = expected["id"]
                        current = next(item for item in self.procedure()["steps"] if item["step_id"] == step)
                        if current["done"]:
                            continue
                        self.assertEqual(self.procedure()["active_step"], step)
                        if step == "SYNC_DG2":
                            self.until(lambda: self.module.get_state()["dg2_sync_ready"], 40)
                        if step == "CLEAN_SEPARATOR":
                            self.assertEqual(await self.command("stop_separator"), [])
                        if step == "START_PUMP2":
                            args = {"fuel_conditioning": (), "cooling_system": ("P2",)}.get(lab, (2,))
                            command = ("start_pump", *args)
                        elif step == "RESTORE_HEATING":
                            command = ("restore_heater" if lab == "oily_water_separator" else "restore_heating",)
                        else:
                            command = OPERATOR_STEPS.get(step)
                        if command:
                            self.assertEqual(await self.command(*command), [])
                        if self.procedure()["active_step"] == step:
                            self.until(lambda: self.procedure()["active_step"] != step, 250)
                        self.assertFalse(self.procedure()["hard_fail"])
                    self.assertEqual(self.procedure()["report"]["score_pct"], 100)

    async def test_hydrophore_standby_does_not_restart_failed_primary(self):
        self.begin("hydrophore", "hydro_pump_fail")
        await self.command("start_pump", 1)
        self.assertFalse(self.module.get_state()["pump_running"])
        await self.command("start_pump", 2)
        self.ticks(30)
        state = self.module.get_state()
        self.assertFalse(state["pump_running"])
        self.assertTrue(state["pump2_running"])
        self.assertGreater(state["tank_pressure_bar"], 2.5)
        await self.command("stop_pump", 1)
        self.assertTrue(self.module.get_state()["pump2_running"])

    async def test_boiler_firing_changes_pressure_and_low_water_extinguishes(self):
        self.begin("boiler", "boiler_high_demand")
        self.ticks(12)
        low = self.module.get_state()["steam_pressure_bar"]
        await self.command("increase_firing")
        self.ticks(30)
        recovered = self.module.get_state()
        self.assertEqual(recovered["firing_rate_pct"], 100)
        self.assertGreater(recovered["steam_pressure_bar"], low + 1)
        self.module._physics.s.water_level_pct = 9.0
        self.ticks()
        self.assertFalse(self.module.get_state()["flame_on"])
        self.assertTrue(self.procedure()["hard_fail"])

    async def test_generator_shares_load_only_after_operator_transfer(self):
        self.begin("diesel_generator", "dg_overload")
        self.ticks(80)
        self.assertGreater(self.module.get_state()["dg1_load_kw"], 500)
        await self.command("start_dg", 2)
        self.ticks(30)
        self.assertFalse(self.module.get_state()["dg2_cb_closed"])
        await self.command("sync_dg2")
        await self.command("close_breaker", 2)
        self.ticks(8)
        self.assertEqual(self.module.get_state()["dg2_load_kw"], 0)
        await self.command("transfer_load")
        self.ticks(60)
        state = self.module.get_state()
        self.assertLess(state["dg1_load_kw"], 500)
        self.assertGreater(state["dg2_load_kw"], 200)
        self.assertAlmostEqual(state["load_kw"], state["demand_kw"], delta=1)
        self.assertNotIn(("diesel_generator", "DG_OVERLOAD"), self.run.active_alarms)

    async def test_fresh_water_isolation_and_operating_production(self):
        self.begin("fw_generator", "fwg_tube_leak")
        self.ticks()
        self.assertFalse(self.module.get_state()["distillate_to_tank"])
        await self.command("stop_production")
        self.assertEqual(self.module.get_state()["production_rate_lh"], 0)
        self.assertTrue(await self.command("start_production"))
        await self.command("check_tubes")
        await self.command("start_production")
        self.until(lambda: self.module.get_state()["distillate_to_tank"], 100)
        self.ticks(120)
        state = self.module.get_state()
        self.assertAlmostEqual(state["evaporator_temp_c"], 39.3, delta=.6)
        self.assertAlmostEqual(state["production_rate_lh"], 1080, delta=5)

    async def test_steering_feedback_failure_requires_manual_selection_and_movement(self):
        self.begin("steering_gear", "steer_feedback_fail")
        self.assertTrue(await self.command("set_rudder_order", 15))
        self.ticks(10)
        self.assertEqual(self.module.get_state()["rudder_angle_deg"], 0)
        await self.command("switch_manual")
        await self.command("set_rudder_order", 15)
        self.ticks(10)
        self.assertEqual(self.module.get_state()["rudder_angle_deg"], 15)
        self.assertFalse(self.module.get_state()["feedback_ok"])

    async def test_oily_water_monitor_failure_blocks_discharge_even_with_low_display_value(self):
        self.begin("oily_water_separator", "ows_monitor_failure")
        self.ticks()
        state = self.module.get_state()
        self.assertLess(state["oil_content_ppm"], 15)
        self.assertFalse(state["three_way_valve_overboard"])
        await self.command("switch_overboard")
        self.assertTrue(self.procedure()["hard_fail"])
        self.assertFalse(self.module.get_state()["bilge_pump_running"])

    def test_manual_compressor_stop_is_not_a_protective_trip(self):
        self.begin("refrigeration")
        self.module.stop_compressor()
        self.ticks(40)
        self.assertNotIn(("refrigeration", "REFRIG_COMPRESSOR_TRIP"), self.run.active_alarms)

    def test_cooling_suction_fault_is_reduced_flow_and_not_a_tripped_pump(self):
        self.begin("cooling_system", "csf_sw_shortage")
        self.ticks()
        state = self.module.get_state()
        self.assertEqual(state["p1_stage"], "running")
        self.assertLess(state["p1_flow_ls"], 8)
        self.module.start_pump("P2")
        self.ticks()
        self.assertEqual(self.module.get_state()["p2_flow_ls"], 25)
        self.assertGreater(self.module.get_state()["cooling_flow_ls"], 25)

    def test_fuel_pump_stays_off_during_a_blackout(self):
        self.begin("fuel_conditioning")
        self.run.inject_fault("diesel_generator", "dg_blackout")
        self.ticks(10)
        state = self.module.get_state()
        self.assertFalse(state["supply_pump_running"])
        self.assertFalse(state["standby_pump_running"])
        self.assertEqual(state["flow_ls"], 0)

    def test_nominal_operation_holds_steady_for_five_minutes(self):
        self.ticks(300)
        self.assertFalse(self.run.active_alarms)
        boiler = self.run.modules["boiler"].get_state()
        hydrophore = self.run.modules["hydrophore"].get_state()
        self.assertAlmostEqual(boiler["steam_pressure_bar"], 7.0, places=1)
        self.assertAlmostEqual(boiler["water_level_pct"], 60.0, places=1)
        self.assertAlmostEqual(hydrophore["tank_pressure_bar"], 3.5, places=1)
        self.assertAlmostEqual(hydrophore["tank_level_pct"], 60.0, places=1)
