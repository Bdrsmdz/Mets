"""
marine_simulator/core/simulation_engine.py
===========================================
SimulationEngine — orchestrates all registered lab modules.

Features:
  • Robust tick loop: a broken module never stops the others (Feature 1)
  • Power coupling: reads DG bus state after each tick and propagates
    set_power_available() to all non-DG modules (Feature 3)
  • tick_count property tracks total ticks; reset_all() zeroes it
  • reset_all() continues past a broken module's reset()
"""
from __future__ import annotations
import logging
from typing import Dict, List

log = logging.getLogger(__name__)

class SimulationEngine:

    BLACKOUT_VOLTAGE_THRESHOLD = 50.0   # V below which power is considered lost

    def __init__(self):
        self._modules: Dict[str, object] = {}   # module_id → module
        self._tick_count: int = 0
        self.power_available: bool = True
        self._step_errors: set[str] = set()

    # ── Module registry ────────────────────────────────────────────────────────

    def register(self, module) -> None:
        self._modules[module.module_id] = module

    def registered_modules(self) -> List:
        return list(self._modules.values())

    # ── Tick ──────────────────────────────────────────────────────────────────

    def tick(self) -> None:
        """
        Run one simulation tick.

        Report a module failure once and continue updating the other modules.
        """
        for mid, mod in self._modules.items():
            try:
                mod.step()
            except Exception:
                if mid not in self._step_errors:
                    log.exception("Simulation tick failed in %s", mid)
                    self._step_errors.add(mid)
            else:
                self._step_errors.discard(mid)

        self._tick_count += 1
        self.sync_power()

    def sync_power(self) -> None:
        """
        Feature 3 — Cross-module power coupling.

        Read the DG module's bus voltage (if registered) and propagate
        power_available to all other modules.  DG module itself is excluded
        from receiving set_power_available() calls.
        """
        dg = self._modules.get("diesel_generator")
        if dg is None:
            return   # no DG registered — assume power available

        try:
            state = dg.get_state()
            voltage = state.get("voltage_v", 400.0)
            new_power = state.get("bus_live", True) and voltage >= self.BLACKOUT_VOLTAGE_THRESHOLD
        except Exception:
            log.exception("Could not read generator bus state")
            return

        power_changed = new_power != self.power_available
        self.power_available = new_power
        for mod_id, mod in self._modules.items():
            if mod_id != "diesel_generator" and (power_changed or getattr(mod, "_power_available", new_power) != new_power):
                if hasattr(mod, "set_power_available"):
                    mod.set_power_available(new_power)

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def tick_count(self) -> int:
        return self._tick_count

    # ── Reset ─────────────────────────────────────────────────────────────────

    def reset_all(self) -> None:
        """Reset every registered module. Broken reset() methods are skipped."""
        self._tick_count    = 0
        self.power_available = True
        for mod in list(self._modules.values()):
            try:
                mod.reset()
            except Exception:
                pass
        # FIX #50: Sync power state immediately after reset
        self.sync_power()
