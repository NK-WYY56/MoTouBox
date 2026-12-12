"""Dual-state Handlebar GPIO Finite State Machine + PhotoMOS Fail-Safe Controller.

Hardware architecture (Radxa Zero 3W gpiochip3):
- Lines 1, 2, 8 (UP/DOWN/OK): high-impedance unidirectional Schottky passive sniff (active-low).
- Line 9 (BACK): sampled upstream on handlebar side before AQY412EH Pin 3 (active-low).
- Line 10 (PHOTOMOS_CTRL): drives AQY412EH 1 Form B (NC) solid-state relay via 330R + 10k pull-down.
    0 (LOW)  -> STATE_OEM_PASSTHROUGH (BACK directly passed to cluster; fail-safe on power-off/crash)
    1 (HIGH) -> STATE_CARPLAY_INTERCEPT (BACK isolated from cluster; short press sends ESC/BACK,
                hold >= 550ms drops PHOTOMOS_CTRL=0 immediately while finger stays held for Seamless Handover)
"""

from __future__ import annotations

import enum
import logging
import queue
import threading
import time
from typing import Callable, Dict, Optional

from .config import GpioConfig

logger = logging.getLogger("siqi.gpio")


class SystemState(enum.Enum):
    OEM_PASSTHROUGH = "OEM_PASSTHROUGH"
    CARPLAY_INTERCEPT = "CARPLAY_INTERCEPT"


class KeyEventAction(enum.Enum):
    UP = "UP"
    DOWN = "DOWN"
    LEFT = "LEFT"
    RIGHT = "RIGHT"
    OK_SHORT = "OK_SHORT"
    SIRI = "SIRI"
    HOME = "HOME"
    PREV_TRACK = "PREV_TRACK"
    NEXT_TRACK = "NEXT_TRACK"
    BACK_SHORT = "BACK_SHORT"
    HANDOVER_TO_OEM = "HANDOVER_TO_OEM"
    RESET_BT_PAIRING = "RESET_BT_PAIRING"


class GpioBackend:
    """Abstract GPIO I/O backend so production uses libgpiod and tests use deterministic mocks."""

    def setup(
        self,
        inputs: list[int],
        output_line: int,
        initial_output: int = 0,
        extra_outputs: Optional[Dict[int, int]] = None,
    ) -> None:
        raise NotImplementedError

    def read_inputs(self) -> Dict[int, int]:
        """Return {line: level} where physical active-low pressed = 0, released = 1."""
        raise NotImplementedError

    def write_output(self, line: int, value: int) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class MockGpioBackend(GpioBackend):
    """In-memory deterministic GPIO backend for bench simulation and unit tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.inputs: Dict[int, int] = {}
        self.output_line: int = -1
        self.outputs: Dict[int, int] = {}
        self.output_value: int = 0
        self.output_history: list[int] = []
        self.output_events: list[tuple[int, int]] = []
        self.closed = False

    def setup(
        self,
        inputs: list[int],
        output_line: int,
        initial_output: int = 0,
        extra_outputs: Optional[Dict[int, int]] = None,
    ) -> None:
        with self._lock:
            self.inputs = {line: 1 for line in inputs}
            self.output_line = output_line
            self.outputs = {output_line: 1 if initial_output else 0}
            if extra_outputs:
                for line, val in extra_outputs.items():
                    self.outputs[line] = 1 if val else 0
            self.output_value = self.outputs[output_line]
            self.output_history.append(self.output_value)
            self.output_events.append((output_line, self.output_value))
            self.closed = False

    def get_output_value(self, line: int) -> int:
        with self._lock:
            return self.outputs.get(line, 0)

    def set_input_level(self, line: int, level: int) -> None:
        with self._lock:
            self.inputs[line] = 1 if level else 0

    def read_inputs(self) -> Dict[int, int]:
        with self._lock:
            return dict(self.inputs)

    def write_output(self, line: int, value: int) -> None:
        with self._lock:
            v = 1 if value else 0
            self.outputs[line] = v
            if line == self.output_line or self.output_line < 0:
                self.output_line = line
                self.output_value = v
                self.output_history.append(v)
            self.output_events.append((line, v))

    def close(self) -> None:
        with self._lock:
            for line in list(self.outputs.keys()):
                self.outputs[line] = 0
                self.output_events.append((line, 0))
            if self.output_line >= 0:
                self.output_value = 0
                self.output_history.append(0)
            self.closed = True


class LibgpiodBackend(GpioBackend):
    """Supports both python3-gpiod v2.x (Debian Bookworm+) and legacy v1.x bindings."""

    def __init__(self, chip_path: str) -> None:
        self.chip_path = chip_path
        self._api_version = 0
        self._request = None  # v2 LineRequest
        self._val_active = None
        self._val_inactive = None
        self._chip = None     # v1 Chip
        self._in_bulk = None  # v1 LineBulk for single-ioctl reads
        self._in_lines: Dict[int, object] = {}
        self._out_lines: Dict[int, object] = {}
        self._output_line_nums: list[int] = []
        self._input_nums: list[int] = []

    def setup(
        self,
        inputs: list[int],
        output_line: int,
        initial_output: int = 0,
        extra_outputs: Optional[Dict[int, int]] = None,
    ) -> None:
        import gpiod  # type: ignore

        self._input_nums = list(inputs)
        output_map: Dict[int, int] = {output_line: 1 if initial_output else 0}
        if extra_outputs:
            for line, val in extra_outputs.items():
                output_map[line] = 1 if val else 0
        self._output_line_nums = list(output_map.keys())

        if hasattr(gpiod, "request_lines") and hasattr(gpiod, "LineSettings"):
            from gpiod.line import Bias, Direction, Value  # type: ignore

            self._api_version = 2
            self._val_active = Value.ACTIVE
            self._val_inactive = Value.INACTIVE
            cfg: Dict[int, object] = {}
            for line in inputs:
                cfg[line] = gpiod.LineSettings(
                    direction=Direction.INPUT,
                    bias=Bias.DISABLED,  # external 10k pull-up + 1N5819 diode owns bias
                )
            for out_num, init_val in output_map.items():
                cfg[out_num] = gpiod.LineSettings(
                    direction=Direction.OUTPUT,
                    output_value=Value.ACTIVE if init_val else Value.INACTIVE,
                )
            self._request = gpiod.request_lines(
                self.chip_path,
                consumer="siqi-relay",
                config=cfg,
            )
        else:
            self._api_version = 1
            chip_name = self.chip_path.rsplit("/", 1)[-1]
            self._chip = gpiod.Chip(chip_name)
            try:
                bulk = self._chip.get_lines(inputs)
                bulk.request(consumer="siqi-relay", type=gpiod.LINE_REQ_DIR_IN)
                self._in_bulk = bulk
            except Exception:
                self._in_bulk = None
                for line_num in inputs:
                    line = self._chip.get_line(line_num)
                    line.request(consumer="siqi-relay", type=gpiod.LINE_REQ_DIR_IN)
                    self._in_lines[line_num] = line
            for out_num, init_val in output_map.items():
                out = self._chip.get_line(out_num)
                out.request(
                    consumer="siqi-relay",
                    type=gpiod.LINE_REQ_DIR_OUT,
                    default_vals=[1 if init_val else 0],
                )
                self._out_lines[out_num] = out

        logger.info("Initialized libgpiod v%d on %s", self._api_version, self.chip_path)

    def read_inputs(self) -> Dict[int, int]:
        if self._api_version == 2 and self._request is not None:
            vals = self._request.get_values(self._input_nums)
            active = self._val_active
            return {
                line: (1 if val == active else 0)
                for line, val in zip(self._input_nums, vals)
            }
        if self._in_bulk is not None:
            vals = self._in_bulk.get_values()
            return {line: int(v) for line, v in zip(self._input_nums, vals)}
        return {line: int(obj.get_value()) for line, obj in self._in_lines.items()}

    def write_output(self, line: int, value: int) -> None:
        if self._api_version == 2 and self._request is not None:
            self._request.set_value(line, self._val_active if value else self._val_inactive)
        elif line in self._out_lines:
            self._out_lines[line].set_value(1 if value else 0)

    def close(self) -> None:
        for out_num in self._output_line_nums:
            try:
                self.write_output(out_num, 0)
            except Exception:
                pass
        try:
            if self._request is not None:
                self._request.release()
                self._request = None
        except Exception:
            pass
        try:
            if self._in_bulk is not None:
                self._in_bulk.release()
                self._in_bulk = None
        except Exception:
            pass
        for obj in self._in_lines.values():
            try:
                obj.release()
            except Exception:
                pass
        self._in_lines.clear()
        for out_obj in self._out_lines.values():
            try:
                out_obj.release()
            except Exception:
                pass
        self._out_lines.clear()
        if self._chip is not None:
            try:
                self._chip.close()
            except Exception:
                pass
            self._chip = None


class _DebouncedInput:
    def __init__(self, line: int, name: str, now_s: float) -> None:
        self.line = line
        self.name = name
        self.raw_level = 1
        self.raw_changed_s = now_s
        self.stable_level = 1
        self.pressed_since_s: Optional[float] = None
        self.long_handled = False
        self.ignore_until_release = False
        self.next_repeat_s: Optional[float] = None


class GpioHandlebarController:
    """Polled/debounced FSM translating 4-key 450RR handlebar switches & PhotoMOS state."""

    def __init__(
        self,
        config: Optional[GpioConfig] = None,
        backend: Optional[GpioBackend] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config or GpioConfig()
        self.backend = backend or LibgpiodBackend(self.config.chip_path)
        self._clock = clock
        self._lock = threading.RLock()
        self._state = SystemState.OEM_PASSTHROUGH
        self._photomos_level = 0
        self._casting_active = False
        self._running = False
        self._poll_thread: Optional[threading.Thread] = None
        self._dispatch_thread: Optional[threading.Thread] = None
        self._action_queue: queue.Queue[Optional[KeyEventAction]] = queue.Queue(maxsize=64)
        self._async_dispatch = False
        self._ok_double_click_enabled = True
        self._launcher_mode = False

        now_s = self._clock()
        self._inputs: Dict[str, _DebouncedInput] = {
            "UP": _DebouncedInput(self.config.line_up, "UP", now_s),
            "DOWN": _DebouncedInput(self.config.line_down, "DOWN", now_s),
            "OK": _DebouncedInput(self.config.line_ok, "OK", now_s),
            "BACK": _DebouncedInput(self.config.line_back, "BACK", now_s),
        }
        if self.config.line_left is not None:
            self._inputs["LEFT"] = _DebouncedInput(self.config.line_left, "LEFT", now_s)
        if self.config.line_right is not None:
            self._inputs["RIGHT"] = _DebouncedInput(self.config.line_right, "RIGHT", now_s)

        self._ok_pending_clicks = 0
        self._ok_last_release_s = 0.0
        self._handover_cooldown_until_s = 0.0
        self._handover_chop_at_s: Optional[float] = None
        self._handover_wait_release_until_s: Optional[float] = None
        self._last_user_activity_s = now_s - max(10.0, self.config.sim_trigger_quiet_window_s + 1.0)
        self._auto_fullscreen_fired_boot = False
        self._manual_exit_locked = False
        self._sim_release_at_s: Optional[float] = None
        self._sim_trigger_active = False
        self._sim_mask_until_s = 0.0
        self._bt_combo_since_s: Optional[float] = None
        self._bt_combo_fired = False

        self.on_action: Optional[Callable[[KeyEventAction], None]] = None
        self.on_state_changed: Optional[Callable[[SystemState], None]] = None

    @property
    def state(self) -> SystemState:
        return self._state

    @property
    def photomos_level(self) -> int:
        return self._photomos_level

    @property
    def sim_trigger_active(self) -> bool:
        return self._sim_trigger_active

    @property
    def manual_exit_locked(self) -> bool:
        return self._manual_exit_locked

    def start(self, spawn_thread: bool = True) -> None:
        with self._lock:
            if self._running:
                return
            input_lines = [inp.line for inp in self._inputs.values()]
            extra_outputs: Dict[int, int] = {}
            if self.config.line_sim_trigger is not None:
                extra_outputs[self.config.line_sim_trigger] = 0
            self.backend.setup(
                input_lines,
                self.config.line_photomos_ctrl,
                initial_output=0,
                extra_outputs=extra_outputs,
            )
            self._state = SystemState.OEM_PASSTHROUGH
            self._photomos_level = 0
            self._handover_chop_at_s = None
            self._handover_wait_release_until_s = None
            self._running = True
            self._async_dispatch = spawn_thread
            if spawn_thread:
                self._dispatch_thread = threading.Thread(
                    target=self._dispatch_loop, name="GpioActionDispatch", daemon=True
                )
                self._dispatch_thread.start()
                self._poll_thread = threading.Thread(
                    target=self._poll_loop, name="GpioFsmPoll", daemon=True
                )
                self._poll_thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._casting_active = False
            self._handover_chop_at_s = None
            self._handover_wait_release_until_s = None
            self._release_sim_trigger_locked()
            self._set_state(SystemState.OEM_PASSTHROUGH)
            self._write_photomos_locked(0)
        try:
            self._action_queue.put_nowait(None)
        except queue.Full:
            pass
        if self._poll_thread is not None and self._poll_thread.is_alive():
            self._poll_thread.join(timeout=1.0)
        self._poll_thread = None
        if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=1.0)
        self._dispatch_thread = None
        self._async_dispatch = False
        self.backend.close()

    def set_ok_double_click_enabled(self, enabled: bool) -> None:
        """Enable/disable OK double-click wait (disabled -> 0ms wait after OK release)."""
        with self._lock:
            self._ok_double_click_enabled = bool(enabled)
            if not self._ok_double_click_enabled and self._ok_pending_clicks == 1:
                self._ok_pending_clicks = 0

    def set_launcher_mode(self, enabled: bool) -> None:
        """When showing Launcher UI, fire OK/LEFT/RIGHT immediately on press (falling edge, ~6ms)."""
        with self._lock:
            self._launcher_mode = bool(enabled)
            if self._launcher_mode and self._ok_pending_clicks == 1:
                self._ok_pending_clicks = 0

    def set_casting_active(self, active: bool) -> None:
        """Called by KoveClusterServer when 15456 video streaming opens or closes."""
        with self._lock:
            self._casting_active = active
            if active:
                # Cancel any ongoing simulated long-press UP and handover pulse once cluster enters fullscreen
                self._handover_chop_at_s = None
                self._handover_wait_release_until_s = None
                self._release_sim_trigger_locked()
            self._set_state(
                SystemState.CARPLAY_INTERCEPT if active else SystemState.OEM_PASSTHROUGH
            )

    def can_auto_trigger_fullscreen(self) -> tuple[bool, str]:
        """Anti-fight interlock checks before automatically pulling UP line to enter fullscreen."""
        with self._lock:
            if self.config.line_sim_trigger is None:
                return False, "sim_trigger_pin_disabled"
            if self._casting_active:
                return False, "already_casting"
            if self._manual_exit_locked:
                return False, "manual_exit_locked"
            if self._auto_fullscreen_fired_boot:
                return False, "already_fired_this_boot"
            idle_s = self._clock() - self._last_user_activity_s
            if idle_s < self.config.sim_trigger_quiet_window_s:
                return False, f"rider_active ({idle_s:.2f}s < {self.config.sim_trigger_quiet_window_s:.1f}s)"
            return True, "ok"

    def trigger_auto_fullscreen(
        self, duration_ms: Optional[int] = None, force: bool = False
    ) -> bool:
        """Pulse Pin 7 HIGH (`PC817C`/`2N7000`) to simulate holding UP and launch cluster fullscreen."""
        with self._lock:
            if self.config.line_sim_trigger is None:
                return False
            if not force:
                allowed, reason = self.can_auto_trigger_fullscreen()
                if not allowed:
                    logger.info("Auto-fullscreen skipped: %s", reason)
                    return False
                self._auto_fullscreen_fired_boot = True
            dur_ms = duration_ms if duration_ms is not None else self.config.sim_trigger_duration_ms
            now_s = self._clock()
            self._sim_trigger_active = True
            self._sim_release_at_s = now_s + (dur_ms / 1000.0)
            self.backend.write_output(self.config.line_sim_trigger, 1)
            logger.info(
                "SIM_TRIGGER HIGH (line %d) for %d ms to enter cluster fullscreen",
                self.config.line_sim_trigger,
                dur_ms,
            )
            return True

    def _release_sim_trigger_locked(self) -> None:
        self._sim_release_at_s = None
        if self._sim_trigger_active and self.config.line_sim_trigger is not None:
            self.backend.write_output(self.config.line_sim_trigger, 0)
            # Keep masking KEY_UP for 80ms after release while RC filter voltage rises back to HIGH
            self._sim_mask_until_s = self._clock() + 0.08
            logger.info("SIM_TRIGGER released -> LOW (line %d)", self.config.line_sim_trigger)
        self._sim_trigger_active = False

    def _write_photomos_locked(self, level: int) -> None:
        v = 1 if level else 0
        self._photomos_level = v
        self.backend.write_output(self.config.line_photomos_ctrl, v)

    def _set_state(self, new_state: SystemState) -> None:
        if new_state == self._state:
            return
        self._state = new_state
        level = 1 if new_state == SystemState.CARPLAY_INTERCEPT else 0
        self._write_photomos_locked(level)
        self._ok_pending_clicks = 0
        for inp in self._inputs.values():
            inp.next_repeat_s = None
        logger.info("FSM state -> %s (PHOTOMOS_CTRL=%d)", new_state.value, level)
        if self.on_state_changed:
            try:
                self.on_state_changed(new_state)
            except Exception:
                logger.exception("on_state_changed failed")

    def _poll_loop(self) -> None:
        while self._running:
            self.step()
            time.sleep(self.config.poll_interval_s)

    def _dispatch_loop(self) -> None:
        while True:
            action = self._action_queue.get()
            if action is None:
                if not self._running:
                    break
                continue
            self._invoke_action(action)

    def _invoke_action(self, action: KeyEventAction) -> None:
        logger.info("Handlebar event -> %s", action.value)
        cb = self.on_action
        if cb:
            try:
                cb(action)
            except Exception:
                logger.exception("on_action handler failed for %s", action)

    def step(self) -> None:
        """Execute a single debounce & FSM evaluation tick (exposed cleanly for unit tests)."""
        now_s = self._clock()
        levels = self.backend.read_inputs()
        actions_to_emit: list[KeyEventAction] = []

        with self._lock:
            debounce_s = self.config.debounce_ms / 1000.0
            in_cooldown = now_s < self._handover_cooldown_until_s

            # Auto-release simulated UP hold once hold duration completes
            if self._sim_trigger_active and self._sim_release_at_s is not None and now_s >= self._sim_release_at_s:
                self._release_sim_trigger_locked()

            for key_name, inp in self._inputs.items():
                raw = 1 if levels.get(inp.line, 1) else 0
                if raw != inp.raw_level:
                    inp.raw_level = raw
                    inp.raw_changed_s = now_s

                if raw != inp.stable_level and (now_s - inp.raw_changed_s) >= debounce_s:
                    prev_stable = inp.stable_level
                    inp.stable_level = raw

                    if prev_stable == 1 and raw == 0:
                        # Falling edge (key pressed): suppress if caused by our own SIM_TRIGGER on UP
                        sim_masked = self._sim_trigger_active or now_s < self._sim_mask_until_s
                        if not (key_name == "UP" and sim_masked):
                            self._last_user_activity_s = now_s
                        inp.pressed_since_s = now_s
                        inp.long_handled = False
                        inp.next_repeat_s = None
                        inp.ignore_until_release = in_cooldown or (
                            key_name == "UP" and sim_masked
                        )
                        if (
                            not inp.ignore_until_release
                            and self._state == SystemState.CARPLAY_INTERCEPT
                        ):
                            if key_name == "UP":
                                actions_to_emit.append(KeyEventAction.UP)
                                if self.config.nav_repeat_interval_ms > 0:
                                    inp.next_repeat_s = now_s + (self.config.nav_repeat_delay_ms / 1000.0)
                            elif key_name == "DOWN":
                                actions_to_emit.append(KeyEventAction.DOWN)
                                if self.config.nav_repeat_interval_ms > 0:
                                    inp.next_repeat_s = now_s + (self.config.nav_repeat_delay_ms / 1000.0)
                            elif self._launcher_mode:
                                if key_name == "OK":
                                    inp.long_handled = True
                                    self._ok_pending_clicks = 0
                                    actions_to_emit.append(KeyEventAction.OK_SHORT)
                                elif key_name == "LEFT":
                                    inp.long_handled = True
                                    actions_to_emit.append(KeyEventAction.LEFT)
                                elif key_name == "RIGHT":
                                    inp.long_handled = True
                                    actions_to_emit.append(KeyEventAction.RIGHT)

                    elif prev_stable == 0 and raw == 1:
                        # Rising edge (key released)
                        was_long = inp.long_handled
                        ignored = inp.ignore_until_release
                        inp.pressed_since_s = None
                        inp.long_handled = False
                        inp.ignore_until_release = False
                        inp.next_repeat_s = None

                        if not ignored and not was_long:
                            if self._state == SystemState.CARPLAY_INTERCEPT:
                                if key_name == "OK":
                                    if not self._ok_double_click_enabled:
                                        self._ok_pending_clicks = 0
                                        actions_to_emit.append(KeyEventAction.OK_SHORT)
                                    elif (
                                        self._ok_pending_clicks == 1
                                        and (now_s - self._ok_last_release_s)
                                        <= self.config.ok_double_click_ms / 1000.0
                                    ):
                                        self._ok_pending_clicks = 0
                                        actions_to_emit.append(KeyEventAction.HOME)
                                    else:
                                        self._ok_pending_clicks = 1
                                        self._ok_last_release_s = now_s
                                elif key_name == "BACK":
                                    actions_to_emit.append(KeyEventAction.BACK_SHORT)
                                elif key_name == "LEFT":
                                    actions_to_emit.append(KeyEventAction.LEFT)
                                elif key_name == "RIGHT":
                                    actions_to_emit.append(KeyEventAction.RIGHT)

            # Evaluate BT reset combo before hold actions/auto-repeat:
            # - Kove 450RR has a single UP/DOWN seesaw rocker, so primary combo is UP + OK >= 3s!
            # - UP + DOWN >= 3s remains supported for separate-button 6-key handlebars.
            up_in = self._inputs["UP"]
            dn_in = self._inputs["DOWN"]
            ok_in = self._inputs["OK"]
            up_dn_held = (
                up_in.stable_level == 0
                and dn_in.stable_level == 0
                and not up_in.ignore_until_release
                and not dn_in.ignore_until_release
            )
            up_ok_held = (
                up_in.stable_level == 0
                and ok_in.stable_level == 0
                and not up_in.ignore_until_release
                and not ok_in.ignore_until_release
            )
            combo_held = up_ok_held or up_dn_held
            if combo_held:
                up_in.next_repeat_s = None
                dn_in.next_repeat_s = None

            # Continuous hold evaluation while pressed (stable_level == 0)
            for key_name, inp in self._inputs.items():
                if (
                    inp.stable_level == 0
                    and inp.pressed_since_s is not None
                    and not inp.ignore_until_release
                    and not inp.long_handled
                ):
                    held_s = now_s - inp.pressed_since_s
                    if (
                        key_name in ("UP", "DOWN")
                        and not combo_held
                        and self._state == SystemState.CARPLAY_INTERCEPT
                        and self.config.nav_repeat_interval_ms > 0
                        and inp.next_repeat_s is not None
                        and now_s >= inp.next_repeat_s
                    ):
                        actions_to_emit.append(
                            KeyEventAction.UP if key_name == "UP" else KeyEventAction.DOWN
                        )
                        inp.next_repeat_s = now_s + (self.config.nav_repeat_interval_ms / 1000.0)

                    elif (
                        key_name == "OK"
                        and not up_ok_held
                        and held_s >= self.config.ok_long_press_ms / 1000.0
                    ):
                        inp.long_handled = True
                        self._ok_pending_clicks = 0
                        if self._state == SystemState.CARPLAY_INTERCEPT:
                            actions_to_emit.append(KeyEventAction.SIRI)
                        else:
                            # Manual override: long-press OK 0.65s enters CarPlay intercept
                            self._set_state(SystemState.CARPLAY_INTERCEPT)

                    elif key_name == "LEFT" and held_s >= self.config.lr_long_press_ms / 1000.0:
                        inp.long_handled = True
                        if self._state == SystemState.CARPLAY_INTERCEPT:
                            actions_to_emit.append(KeyEventAction.PREV_TRACK)

                    elif key_name == "RIGHT" and held_s >= self.config.lr_long_press_ms / 1000.0:
                        inp.long_handled = True
                        if self._state == SystemState.CARPLAY_INTERCEPT:
                            actions_to_emit.append(KeyEventAction.NEXT_TRACK)

                    elif key_name == "BACK" and held_s >= self.config.back_handover_ms / 1000.0:
                        inp.long_handled = True
                        if self._state == SystemState.CARPLAY_INTERCEPT:
                            # Seamless 1-Hold Handover: close PhotoMOS IMMEDIATELY while BACK is still held
                            # so the cluster sees a clean falling edge, then after back_handover_pulse_ms (150ms)
                            # briefly reopen PhotoMOS until finger release so the cluster receives a textbook
                            # 150ms short-press + release edge and exits fullscreen in ONE single hold!
                            self._manual_exit_locked = True
                            self._set_state(SystemState.OEM_PASSTHROUGH)
                            if self.config.back_handover_pulse_ms > 0:
                                self._handover_chop_at_s = now_s + (self.config.back_handover_pulse_ms / 1000.0)
                                self._handover_wait_release_until_s = None
                            self._handover_cooldown_until_s = (
                                now_s + self.config.handover_cooldown_ms / 1000.0
                            )
                            actions_to_emit.append(KeyEventAction.HANDOVER_TO_OEM)

            # Synthesize a crisp 150ms short-press release edge on the cluster BACK wire during Seamless Handover
            back_in = self._inputs["BACK"]
            if self._handover_chop_at_s is not None:
                if back_in.stable_level == 1:
                    # Rider released BACK naturally -> cluster already received the rising edge
                    self._handover_chop_at_s = None
                elif now_s >= self._handover_chop_at_s:
                    # Rider is still holding BACK -> briefly open AQY412EH to emit clean rising edge now!
                    self._handover_chop_at_s = None
                    if self._state == SystemState.OEM_PASSTHROUGH:
                        self._write_photomos_locked(1)
                        self._handover_wait_release_until_s = now_s + (
                            self.config.back_handover_max_hold_mask_ms / 1000.0
                        )
                        logger.info(
                            "Seamless Handover emitted %dms BACK pulse -> holding PhotoMOS OPEN until finger release",
                            self.config.back_handover_pulse_ms,
                        )
            elif self._handover_wait_release_until_s is not None:
                if back_in.stable_level == 1 or now_s >= self._handover_wait_release_until_s:
                    self._handover_wait_release_until_s = None
                    if self._state == SystemState.OEM_PASSTHROUGH:
                        self._write_photomos_locked(0)
                        logger.info("Seamless Handover finger released -> PhotoMOS restored to 0 (OEM_PASSTHROUGH)")

            # Flush delayed single OK short click after double-click window expires
            if (
                self._ok_pending_clicks == 1
                and self._inputs["OK"].stable_level == 1
                and (now_s - self._ok_last_release_s) > self.config.ok_double_click_ms / 1000.0
            ):
                self._ok_pending_clicks = 0
                if self._state == SystemState.CARPLAY_INTERCEPT:
                    actions_to_emit.append(KeyEventAction.OK_SHORT)

            # Combo shortcut: hold UP + OK (450RR rocker-safe) or UP + DOWN >= combo_reset_bt_ms -> reset BT pairing
            if combo_held:
                if self._bt_combo_since_s is None:
                    self._bt_combo_since_s = now_s
                elif (
                    not self._bt_combo_fired
                    and (now_s - self._bt_combo_since_s) >= self.config.combo_reset_bt_ms / 1000.0
                ):
                    self._bt_combo_fired = True
                    up_in.long_handled = True
                    if up_ok_held:
                        ok_in.long_handled = True
                    if up_dn_held:
                        dn_in.long_handled = True
                    actions_to_emit.append(KeyEventAction.RESET_BT_PAIRING)
            else:
                self._bt_combo_since_s = None
                self._bt_combo_fired = False

        for action in actions_to_emit:
            if self._async_dispatch:
                try:
                    self._action_queue.put_nowait(action)
                except queue.Full:
                    logger.warning("Handlebar action queue full; dropping stale event %s", action.value)
            else:
                self._invoke_action(action)
