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

    def test_unbound_legacy_fan_does_not_infer_hat(self):
        self.assertFalse(self.controller._validate_hat_binding(self.controller.inventory["instances"][0]))
