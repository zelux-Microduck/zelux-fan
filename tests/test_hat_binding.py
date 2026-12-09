import importlib.util
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_socket_contract as fixtures

fanctl = fixtures.fanctl


class HatBindingTests(unittest.TestCase):
    setUp = fixtures.SocketContractTests.setUp
    tearDown = fixtures.SocketContractTests.tearDown
    _sysfs_channel = fixtures.SocketContractTests._sysfs_channel

    def prepare(self):
        root = Path(self._tmp.name)
        tree = root / "proc/device-tree"
        tree.mkdir(parents=True)
        (tree / "compatible").write_bytes(b"xunlong,orangepi-zero3w\0arm,sun60iw2p1\0")
        image = Path(os.environ.get("ZELUX_DEVICE_IMAGE_ROOT", Path(__file__).resolve().parents[2] / "zelux-device-image"))
        spec = importlib.util.spec_from_file_location("fan_hat_test_catalog", image / "overlay/usr/local/lib/zelux/hardware_catalog.py")
        catalog = importlib.util.module_from_spec(spec); spec.loader.exec_module(catalog)
        profiles = image / "profiles"
        fingerprint = catalog.detect_board(profiles / "boards", root)["fingerprint"]
        logical = {"schema": "zelux.hardware-topology/v1", "board_fingerprint": fingerprint,
            "hats": [{"id": "hat-1", "profile_id": "elec-rpi-robot-hat-d1", "upstream": {
                "board_header": "main-40pin", "wiring": "standard"}}],
            "bindings": [{"device_id": "cooling-main", "hat_id": "hat-1", "connector": "J7",
                "usage": "fan-pwm-with-optional-tach", "tach": False}]}
        topology_file = root / "hardware-topology.json"
        topology_file.write_text(json.dumps(logical))
        self.controller.topology_file = topology_file
        readiness = {"mapped_pins": [{"id": "orangepi-zero3w-pin21-pwm0-pe3", "ready": True, "chip": 0, "channel": 0}]}
        instance = {**self.controller.inventory["instances"][0], "pwm_pin": "orangepi-zero3w-pin21-pwm0-pe3", "tach_gpio": None}
        return catalog, profiles, root, readiness, instance

    def test_enable_guard_checks_real_board_and_resources_without_writing(self):
        catalog, profiles, root, readiness, instance = self.prepare()
        with patch.object(self.controller, "_hat_catalog", return_value=(catalog, profiles, root)), \
             patch.object(self.controller, "_pwm_readiness", return_value=readiness):
            self.assertTrue(self.controller._validate_hat_binding(instance))
            instance["pwm"] = {"chip": 9, "channel": 0}
            with self.assertRaisesRegex(fanctl.FanBusyError, "映射变化"):
                self.controller._validate_hat_binding(instance)
            instance["pwm"] = {"chip": 0, "channel": 0}
            (root / "proc/device-tree/compatible").write_bytes(b"unknown,board\0")
            with self.assertRaises(fanctl.FanBusyError):
                self.controller._validate_hat_binding(instance)

    def test_j6_tach_binding_requires_pb4_even_on_same_controller_channel(self):
        catalog, profiles, root, readiness, instance = self.prepare()
        stored = json.loads(self.controller.topology_file.read_text())
        stored["bindings"][0].update(connector="J6", tach=True)
        self.controller.topology_file.write_text(json.dumps(stored))
        gpio = root / "sys/class/gpio/gpiochip512"
        gpio.mkdir(parents=True)
        for name, value in (("base", "512"), ("ngpio", "352"), ("label", "2000000.pinctrl")):
            (gpio / name).write_text(value)
        pin7 = {"id": "orangepi-zero3w-pin7-pwm0-pb4", "ready": False, "chip": 0, "channel": 0}
        readiness["mapped_pins"].append(pin7)
        instance.update(pwm_pin=pin7["id"], tach_gpio=512 + 140)
        with patch.object(self.controller, "_hat_catalog", return_value=(catalog, profiles, root)), \
             patch.object(self.controller, "_pwm_readiness", return_value=readiness):
            with self.assertRaisesRegex(fanctl.FanBusyError, "PWM 尚未就绪"):
                self.controller._validate_hat_binding(instance)
            readiness["mapped_pins"][0]["ready"] = False
            pin7["ready"] = True
            self.assertTrue(self.controller._validate_hat_binding(instance))
            instance["tach_gpio"] = 512 + 128
            with self.assertRaisesRegex(fanctl.FanBusyError, "映射变化"):
                self.controller._validate_hat_binding(instance)

    def test_restart_blocks_only_bound_fan_and_preserves_inventory(self):
        catalog, profiles, root, readiness, instance = self.prepare()
        self.controller._save_inventory({**self.controller.inventory, "instances": [instance]})
        (root / "proc/device-tree/compatible").write_bytes(b"unknown,board\0")
        with patch.object(fanctl.Controller, "_hat_catalog", return_value=(catalog, profiles, root)), \
             patch.object(fanctl.Controller, "_pwm_readiness", return_value=readiness):
            restarted = fanctl.Controller({"fan": {"inventory_file": str(self.controller.inventory_file),
                "topology_file": str(self.controller.topology_file)}})
        self.assertEqual(restarted.fans, [])
        self.assertTrue(restarted.inventory["instances"][0]["enabled"])
        self.assertIn("cooling-main", restarted.status()["topology_blocked"])
        with patch.object(restarted, "_hat_catalog", return_value=(catalog, profiles, root)), \
             patch.object(restarted, "_pwm_readiness", return_value=readiness):
            request = {"op": "enable", "instance_id": "cooling-main"}
            self.assertFalse(restarted.handle(request)["ok"])
            (root / "proc/device-tree/compatible").write_bytes(b"xunlong,orangepi-zero3w\0arm,sun60iw2p1\0")
            self.assertTrue(restarted.handle(request)["ok"])
        self.assertEqual([ch.id for ch in restarted.fans], ["cooling-main"])
        self.assertFalse(restarted.status()["topology_blocked"])

    def test_running_bound_fan_rejects_same_channel_tach_change_before_output(self):
        catalog, profiles, root, readiness, instance = self.prepare()
        request = {"op": "update", "instance_id": instance["id"],
                   "instance": {**instance, "tach_gpio": 123}}
        before = self.controller._inventory_copy()
        with patch.object(self.controller, "_hat_catalog", return_value=(catalog, profiles, root)), \
             patch.object(self.controller, "_pwm_readiness", return_value=readiness), \
             patch.object(self.controller.fans[0], "apply", side_effect=AssertionError("PWM write")):
            result = self.controller.handle(request)
        self.assertFalse(result["ok"], result)
        self.assertIn("绑定期间", result["error"])
        self.assertEqual(self.controller.inventory, before)

    def test_socket_delete_and_electrical_changes_require_unbinding_first(self):
        _, _, _, _, instance = self.prepare()
        ctrl = self.controller
        ctrl._persist_instances([instance])
        delete = {"op": "delete", "instance_id": instance["id"], "confirm": True}
        updates = ({"pwm": {"chip": 7, "channel": 0}}, {"pwm_pin": "other"}, {"tach_gpio": 9},
                   {"period_ns": 50000}, {"pulses_per_rev": 4}, {"active_low": True})
        for enabled in (True, False):
            if not enabled:
                with patch.object(ctrl, "_validate_hat_binding", side_effect=AssertionError("live binding check")), \
                     patch.object(ctrl, "_pwm_readiness", side_effect=AssertionError("pinmux probe")):
                    self.assertTrue(ctrl.handle({"op": "disable", "instance_id": instance["id"]})["ok"])
            before = ctrl._inventory_copy()
            self.assertEqual(ctrl.handle(delete).get("code"), "resource_busy")
            for changes in updates:
                for new_enabled in (True, False):
                    with self.subTest(enabled=enabled, new_enabled=new_enabled, changes=changes):
                        result = ctrl.handle({"op": "update", "instance_id": instance["id"],
                                              "instance": {**instance, "enabled": new_enabled, **changes}})
                        self.assertEqual(result.get("code"), "resource_busy")
                        self.assertEqual(ctrl.inventory, before)
        # Hardware apply may compensate a create_disabled before a topology has
        # been committed. Deleting an unbound disabled instance must still work.
        topology = json.loads(ctrl.topology_file.read_text())
        topology["bindings"] = []
        ctrl.topology_file.write_text(json.dumps(topology))
        self.assertTrue(ctrl.handle(delete)["ok"])
        self.assertFalse(ctrl.inventory["instances"])
        new_id = "staged-fan"
        created = ctrl.handle({"op": "create", "instance": {**instance, "id": new_id, "enabled": False}})
        self.assertTrue(created["ok"])
        self.assertTrue(ctrl.handle({**delete, "instance_id": new_id})["ok"])

    def test_restart_with_changed_pwm_gpio_allows_explicit_disable(self):
        _, _, _, readiness, instance = self.prepare()
        readiness["mapped_pins"][0]["gpio"] = 155
        instance["tach_gpio"] = 155
        self.controller._persist_instances([instance])
        with patch.object(fanctl.Controller, "_pwm_readiness", return_value=readiness):
            ctrl = fanctl.Controller({"fan": {"inventory_file": str(self.controller.inventory_file),
                                              "topology_file": str(self.controller.topology_file)}})
            self.assertFalse(ctrl.fans)
            self.assertIn("冲突", ctrl.status()["topology_blocked"][instance["id"]])
            self.assertTrue(ctrl.handle({"op": "disable", "instance_id": instance["id"]})["ok"])
            self.assertFalse(ctrl.inventory["instances"][0]["enabled"])

    def test_unbound_legacy_fan_does_not_infer_hat(self):
        self.assertFalse(self.controller._validate_hat_binding(self.controller.inventory["instances"][0]))
