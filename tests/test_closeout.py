"""Regression coverage for the 2026-11-20 fan closeout; fake sysfs only."""
import asyncio
import json
import threading
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch
import test_socket_contract as fixtures
fanctl = fixtures.fanctl


class CloseoutTests(unittest.TestCase):
    def test_pwm_direction_mapping_and_logical_readback(self):
        channel = self.controller.fans[0]
        for inverse in (False, True):
            channel.active_low = inverse
            for pct in (0, 30, 60, 100):
                with self.subTest(inverse=inverse, pct=pct):
                    expected = round((100 - pct if inverse else pct) * channel.period_ns / 100)
                    self.assertEqual(channel.duty_for_pct(pct), expected)
                    channel.apply(channel.duty_for_pct(pct))
                    self.assertEqual(channel.read_duty(), expected)
                    self.assertEqual(channel.pct(), pct)

    def test_direction_update_persistence_raw_duty_and_rollback(self):
        ctrl = self.controller
        ctrl.handle({"op": "set", "instance_id": "cooling-main", "pct": 60})
        instance = {**ctrl.inventory["instances"][0], "active_low": True}
        result = ctrl.handle({"op": "update", "instance_id": "cooling-main", "instance": instance})
        self.assertTrue(result["ok"], result)
        self.assertEqual(ctrl.fans[0].pct(), 60)
        self.assertEqual(ctrl.fans[0].read_duty(), round(ctrl.fans[0].period_ns * .4))
        restarted = fanctl.Controller({"fan": {"inventory_file": str(ctrl.inventory_file)}})
        self.assertTrue(restarted.fans[0].active_low)
        result = ctrl.handle({"op": "set", "instance_id": "cooling-main",
                              "duty": round(ctrl.fans[0].period_ns * .2)})
        self.assertTrue(result["ok"], result)
        self.assertEqual(ctrl.fans[0].pct(), 80)
        with patch.object(ctrl, "_save_inventory", side_effect=RuntimeError("disk full")):
            result = ctrl.handle({"op": "update", "instance_id": "cooling-main",
                                  "instance": {**instance, "active_low": False}})
        self.assertFalse(result["ok"])
        self.assertTrue(ctrl.fans[0].active_low)
        self.assertEqual(ctrl.fans[0].pct(), 80)
        invalid = ctrl._inventory_copy()
        invalid["instances"][0]["active_low"] = "false"
        with self.assertRaisesRegex(ValueError, "active_low must be boolean"):
            ctrl._validate_inventory(invalid)

    def test_mixed_directions_auto_curve_and_selftest(self):
        ctrl = self.controller
        self._sysfs_channel(fanctl.PWM_ROOT, 1)
        inverse = {**ctrl.inventory["instances"][0], "id": "inverse",
                   "pwm": {"chip": 0, "channel": 1}, "active_low": True}
        result = ctrl.handle({"op": "create", "instance": inverse})
        self.assertTrue(result["ok"], result)
        ctrl.curve = [(30, 30), (80, 100)]
        for temperature, pct in ((30, 30), (80, 100)):
            with patch.object(fanctl, "read_max_temp", return_value=temperature):
                ctrl.to_auto()
            self.assertEqual([f.pct() for f in ctrl.fans], [pct, pct])
            self.assertEqual(ctrl.fans[0].read_duty(), ctrl.fans[0].duty_for_pct(pct))
            self.assertEqual(ctrl.fans[1].read_duty(), ctrl.fans[1].duty_for_pct(pct))
        channel = ctrl.fans[1]
        ctrl._apply_index(1, 60)
        with patch.object(channel, "apply", wraps=channel.apply) as apply, patch.object(fanctl.time, "sleep"):
            ctrl.selftest(1)
        self.assertEqual(apply.call_args_list[0].args, (0,))
        self.assertEqual(channel.pct(), 60)

    def test_board_identity_variants_and_rejections(self):
        for model, compatible, expected in [
            ("Radxa ZERO 3", ["radxa,zero3", "rockchip,rk3566"], True),
            ("Radxa ZERO 3", ["radxa,zero3-aic8800ds2", "rockchip,rk3566"], True),
            ("Radxa ZERO 3W", ["radxa,zero-3w", "rockchip,rk3566"], True),
            ("Radxa ZERO3W", [], True),
            ("Radxa ZERO 3E", ["radxa,zero3", "rockchip,rk3566"], False),
            ("Radxa ZERO 3W", ["radxa,zero-3e", "rockchip,rk3566"], False),
            ("Radxa ZERO 3W", ["unknown,board", "rockchip,rk3566"], False),
            ("Radxa ZERO 3", ["rockchip,rk3566"], False),
            ("Radxa ZERO 3", [], False), ("", [], False),
        ]:
            with self.subTest(model=model, compatible=compatible):
                self.assertEqual(fanctl.pwm_runtime.is_zero3w(model, compatible), expected)

    setUp = fixtures.SocketContractTests.setUp
    tearDown = fixtures.SocketContractTests.tearDown
    _sysfs_channel = fixtures.SocketContractTests._sysfs_channel

    def test_fanctl_rejects_unready_physical_pin_before_pwm_export(self):
        self._pin_gate_patch.stop()
        instance = {"id": "blocked", "name": "Blocked", "driver_id": "zelux.fan.radxa-pwm",
                    "enabled": True, "pwm_pin": "radxa-zero3w-pin24-pwm13-m1",
                    "pwm": {"chip": 0, "channel": 1}, "period_ns": 40000}
        readiness = {"mapped_pins": [{"id": instance["pwm_pin"], "ready": False,
                                       "chip": 0, "channel": 1}]}
        with patch.object(fanctl.Controller, "_pwm_readiness", return_value=readiness):
            with self.assertRaisesRegex(fanctl.FanBusyError, "尚未通过"):
                self.controller._make_instance(instance)
        self.assertFalse((self.controller.fans[0].path().parent / "pwm1").exists())

    def test_create_exports_and_delete_unexports_only_fanctl_owned_pwm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "sys-pwm"
            chip = root / "pwmchip0"
            chip.mkdir(parents=True)
            (chip / "npwm").write_text("1")
            inventory = Path(tmp) / "inventory.json"
            ownership = Path(tmp) / "pwm-owned.json"
            controller = fanctl.Controller({"fan": {"inventory_file": str(inventory)}})
            real_write = fanctl.Path.write_text
            def sysfs_write(path, data, *args, **kwargs):
                value = str(data)
                if path.name == "export":
                    node = path.parent / f"pwm{value}"
                    node.mkdir()
                    for attr, initial in (("enable", "0"), ("period", "0"), ("duty_cycle", "0")):
                        (node / attr).write_text(initial)
                    return len(value)
                if path.name == "unexport":
                    node = path.parent / f"pwm{value}"
                    for attr in ("enable", "period", "duty_cycle"):
                        (node / attr).unlink()
                    node.rmdir()
                    return len(value)
                return real_write(path, data, *args, **kwargs)
            instance = {"id": "owned", "name": "Owned", "driver_id": "zelux.fan.radxa-pwm",
                        "enabled": True, "pwm": {"chip": 0, "channel": 0}, "period_ns": 40000}
            with patch.object(fanctl, "PWM_ROOT", root), \
                 patch.object(fanctl, "_PWM_OWNERSHIP_FILE", ownership), \
                 patch.object(fanctl, "_PWM_EXPORTED_BY_US", set()), \
                 patch.object(fanctl.Path, "write_text", sysfs_write):
                created = controller.handle({"op": "create", "instance": instance})
                self.assertTrue(created["ok"], created)
                self.assertTrue((chip / "pwm0").is_dir())
                self.assertEqual(__import__("json").loads(ownership.read_text()), [[0, 0]])
                # New service process reconstructs the channel from inventory and ledger.
                restarted = fanctl.Controller({"fan": {"inventory_file": str(inventory)}})
                self.assertTrue(restarted.fans[0]._exported_by_us)
                deleted = restarted.handle({"op": "delete", "instance_id": "owned", "confirm": True})
                self.assertTrue(deleted["ok"], deleted)
                self.assertFalse((chip / "pwm0").exists())
                self.assertTrue(deleted["released"][0]["unexported"])
                self.assertEqual(__import__("json").loads(ownership.read_text()), [])
    def test_pwm_readiness_maps_controller_by_device_identity(self):
        channel = self.controller.fans[0]
        (channel.path().parent / "npwm").write_text("1")
        tree = Path(self._tmp.name) / "device-tree"
        symbols = tree / "__symbols__"
        symbols.mkdir(parents=True)
        ctrl = tree / "pwm13"
        group = tree / "pins13"
        ctrl.mkdir()
        group.mkdir()
        (tree / "model").write_bytes(b"Radxa ZERO 3\0")
        (tree / "compatible").write_bytes(b"radxa,zero3-aic8800ds2\0rockchip,rk3566\0")
        (symbols / "pwm13").write_bytes(b"/pwm13\0")
        (symbols / "pwm13m1_pins").write_bytes(b"/pins13\0")
        (ctrl / "status").write_bytes(b"okay\0")
        (ctrl / "pinctrl-names").write_bytes(b"active\0")
        (ctrl / "pinctrl-0").write_bytes(b"\0\0\0\x12")
        (group / "phandle").write_bytes(b"\0\0\0\x12")
        device = tree.parent / "fe700010.pwm"
        device.mkdir()
        (device / "of_node").symlink_to(ctrl, target_is_directory=True)
        (channel.path().parent / "device").symlink_to(device, target_is_directory=True)
        with patch.object(fanctl, "DEVICE_TREE", tree):
            result = self.controller._pwm_readiness()
            (tree / "model").write_bytes(b"Radxa ZERO 3E\0")
            unsupported = self.controller._pwm_readiness()
        self.assertEqual(unsupported["state"], "unsupported_board")
        self.assertFalse(any(pin["ready"] for pin in unsupported["mapped_pins"]))
        self.assertEqual(result["state"], "runtime_available", result)
        __import__("json").dumps(result)
        pin = next(p for p in result["mapped_pins"] if p["pin"] == 24)
        self.assertTrue(pin["ready"])
        self.assertEqual(pin["device"], "fe700010.pwm")
        self.assertFalse(next(p for p in result["mapped_pins"] if p["pin"] == 21)["registered"])

    def test_boot_mapping_failure_keeps_channel_out_of_thermal_and_tach_loops(self):
        fan = self.controller.fans[0]
        fan.pin_id = "test-pin"
        with patch.object(self.controller, "_validate_physical_pin", side_effect=fanctl.FanBusyError("changed")), \
             patch.object(fan, "apply", side_effect=AssertionError("unverified PWM")):
            self.controller.boot_apply()
        self.assertNotIn(fan, self.controller.fans)
        self.assertEqual(self.controller.status()["topology_blocked"][fan.id], "changed")

    def test_zero_period_is_initialized_before_duty(self):
        channel = self.controller.fans[0]
        node = channel.path()
        (node / "period").write_text("0")
        (node / "duty_cycle").write_text("0")
        writes = []
        original = channel._write
        def strict_write(name, value):
            if name in ("enable", "duty_cycle") and int((node / "period").read_text()) == 0:
                raise RuntimeError("EINVAL: zero period")
            writes.append((name, value))
            original(name, value)
        with patch.object(channel, "_write", side_effect=strict_write):
            channel.apply(12000)
        self.assertEqual(writes, [("period", 40000),
                                  ("duty_cycle", 12000), ("enable", 1)])

    def test_release_fresh_disabled_zero_period_does_not_write_invalid_state(self):
        channel = self.controller.fans[0]
        node = channel.path()
        (node / "period").write_text("0")
        (node / "enable").write_text("0")
        original = fanctl.Path.write_text
        def strict(path, *args, **kwargs):
            if path.parent == node and path.name in ("enable", "duty_cycle"):
                raise OSError(22, "zero-period apply rejected")
            return original(path, *args, **kwargs)
        with patch.object(fanctl.Path, "write_text", strict):
            result = channel.release()
        self.assertTrue(result["ok"], result)

    def test_pwm_and_fg_same_physical_pin_rejected_before_hardware_access(self):
        instance = {"id": "conflict", "name": "Conflict", "driver_id": "zelux.fan.radxa-pwm",
                    "enabled": True, "pwm_pin": "radxa-zero3w-pin21-pwm12-m1",
                    "pwm": {"chip": 1, "channel": 0}, "period_ns": 40000, "tach_gpio": 149}
        mapped = {"mapped_pins": [{"id": instance["pwm_pin"], "gpio": 149}]}
        with patch.object(fanctl.Controller, "_pwm_readiness", return_value=mapped), \
             patch.object(self.controller, "_make_instance", side_effect=AssertionError("hardware access")):
            result = self.controller.handle({"op": "create", "instance": instance})
        self.assertFalse(result["ok"])
        self.assertIn("冲突", result["error"])

    def test_stop_failure_does_not_continue_writing(self):
        channel = self.controller.fans[0]
        with patch.object(channel, "_write", side_effect=RuntimeError("permission denied")) as write:
            with self.assertRaisesRegex(RuntimeError, "permission denied"):
                channel.apply(12000)
        self.assertEqual(write.call_count, 1)

    def test_missing_pwm_can_be_deleted_without_export(self):
        channel = self.controller.fans[0]
        channel.chip, channel.channel, channel._path = 99, 0, None
        result = self.controller.handle({"op": "delete", "instance_id": channel.id, "confirm": True})
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["released"][0]["missing"])
        self.assertEqual(self.controller.inventory["instances"], [])
        self.assertTrue(channel._retired)

    def test_missing_pwm_can_be_disabled(self):
        channel = self.controller.fans[0]
        channel.chip, channel.channel, channel._path = 99, 0, None
        result = self.controller.handle({"op": "disable", "instance_id": channel.id})
        self.assertTrue(result["ok"], result)
        self.assertFalse(self.controller.inventory["instances"][0]["enabled"])

    def test_present_pwm_write_failure_keeps_record(self):
        channel = self.controller.fans[0]
        original = fanctl.Path.write_text
        def denied(path, *args, **kwargs):
            if path.name == "enable":
                raise PermissionError("permission denied")
            return original(path, *args, **kwargs)
        with patch.object(fanctl.Path, "write_text", denied):
            result = self.controller.handle({"op": "delete", "instance_id": channel.id, "confirm": True})
        self.assertFalse(result["ok"])
        self.assertEqual(len(self.controller.inventory["instances"]), 1)

    def test_status_never_samples_rpm_inline(self):
        channel = self.controller.fans[0]
        channel.tach = 149
        with patch.object(channel, "rpm", side_effect=AssertionError("inline sampling")):
            result = self.controller.status()
        self.assertIsNone(result["items"][0]["rpm"])
        self.assertEqual(result["items"][0]["rpm_reason"], "not_sampled")
        channel._rpm_sample = (1200, time.monotonic(), "")
        self.assertEqual(channel.info()["rpm"], 1200)
        channel._rpm_sample = (1200, time.monotonic() - 11, "")
        self.assertIsNone(channel.info()["rpm"])
        self.assertEqual(channel.info()["rpm_reason"], "stale")

    def test_slow_sampler_does_not_block_status_and_delete_fences_it(self):
        async def scenario():
            channel = self.controller.fans[0]
            channel.tach = 149
            entered, finish = threading.Event(), threading.Event()
            def slow_rpm():
                entered.set()
                if not finish.wait(3):
                    raise RuntimeError("test sample wait expired")
                return 1234
            with patch.object(channel, "rpm", side_effect=slow_rpm):
                sample = asyncio.create_task(asyncio.to_thread(channel.sample_rpm))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    result = await asyncio.wait_for(asyncio.to_thread(self.controller.status), 0.5)
                    self.assertIsNone(result["items"][0]["rpm"])
                    deletion = asyncio.create_task(asyncio.to_thread(self.controller.handle,
                        {"op": "delete", "instance_id": channel.id, "confirm": True}))
                    await asyncio.sleep(0)
                    finish.set()
                    self.assertTrue((await asyncio.wait_for(deletion, 2))["ok"])
                    await sample
                    self.assertTrue(channel._retired)
                    with patch.object(channel, "rpm", side_effect=AssertionError("retired sampler")):
                        channel.sample_rpm()
                finally:
                    finish.set()
                    await sample
        asyncio.run(scenario())

    def test_delete_persistence_failure_restores_live_channel(self):
        channel = self.controller.fans[0]
        with patch.object(self.controller, "_save_inventory", side_effect=RuntimeError("disk full")):
            result = self.controller.handle({"op": "delete", "instance_id": channel.id, "confirm": True})
        self.assertFalse(result["ok"])
        self.assertFalse(channel._retired)
        self.assertEqual(len(self.controller.fans), 1)
        self.assertEqual(len(self.controller.inventory["instances"]), 1)

    def test_busy_status_returns_immediately_and_ping_remains_available(self):
        entered, release = threading.Event(), threading.Event()
        def hold():
            with self.controller._inventory_lock:
                entered.set()
                release.wait(3)
        worker = threading.Thread(target=hold)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            started = time.monotonic()
            self.assertEqual(self.controller.handle({"op": "status"})["code"], "resource_busy")
            self.assertTrue(self.controller.handle({"op": "ping"})["ok"])
            self.assertLess(time.monotonic() - started, 0.5)
        finally:
            release.set()
            worker.join(2)

    def test_tach_loop_stops_and_joins_samples(self):
        async def scenario():
            channel = self.controller.fans[0]
            channel.tach = 149
            entered, finish = threading.Event(), threading.Event()
            def sample():
                entered.set()
                finish.wait(2)
            with patch.object(channel, "sample_rpm", side_effect=sample) as sampler:
                task = asyncio.create_task(self.controller.tach_loop())
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1))
                    self.controller._stop.set()
                    finish.set()
                    await asyncio.wait_for(task, 2)
                    self.assertEqual(sampler.call_count, 1)
                finally:
                    finish.set()
                    self.controller._stop.set()
                    await task
        asyncio.run(scenario())

    def test_selftest_reports_restore_failure(self):
        channel = self.controller.fans[0]
        with patch.object(channel, "apply", side_effect=[None, RuntimeError("restore denied")]), patch.object(channel, "rpm", return_value=2000), patch.object(fanctl.time, "sleep"):
            result = self.controller.selftest()
        self.assertFalse(result["ok"])
        self.assertIn("restore denied", result["items"][0]["error"])

    def test_delete_preserves_disk_and_restore_errors(self):
        channel = self.controller.fans[0]
        with patch.object(self.controller, "_save_inventory", side_effect=RuntimeError("disk full")), patch.object(channel, "apply", side_effect=RuntimeError("restore denied")):
            result = self.controller.handle({"op": "delete", "instance_id": channel.id, "confirm": True})
        self.assertFalse(result["ok"])
        self.assertIn("disk full", result["error"])
        self.assertIn("restore denied", result["error"])

    def test_rollback_collects_all_failures_without_losing_tracking(self):
        channel = self.controller.fans.pop()
        with patch.object(self.controller, "_save_inventory", side_effect=RuntimeError("disk full")), patch.object(channel, "apply", side_effect=RuntimeError("restore denied")), patch.object(channel, "release", return_value={"ok": False, "error": "cleanup denied"}):
            details = self.controller._rollback_update(self.controller._inventory_copy(), channel, channel, 70)
        self.assertIn("disk full", details)
        self.assertIn("cleanup denied", details)
        self.assertIn("restore denied", details)
        self.assertIn(channel, self.controller.fans)
        self.assertNotIn("配置已回滚", details)
