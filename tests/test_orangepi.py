"""Orange Pi fake DT/sysfs: no fixed pwmchip or inherited Radxa GPIO."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import test_socket_contract as fixtures

fanctl = fixtures.fanctl


@unittest.skipUnless(os.name == "posix", "device-tree sysfs symlink fixtures require Linux")
class OrangePiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.tree, self.pwm, self.gpio = root / "tree", root / "pwm", root / "gpio"
        self.tree.mkdir()
        self.pwm.mkdir()
        self.gpio.mkdir()
        (self.tree / "compatible").write_bytes(b"xunlong,orangepi-zero3w\0arm,sun60iw2p1\0")
        (self.tree / "model").write_bytes(b"Orange Pi Zero 3W\0")
        (self.tree / "__symbols__").mkdir()
        for symbol, relative in (("pwm0", "soc/pwm@2527000"), ("pwm0_0", "soc/pwm0@2527010"),
                                 ("pwm0_0_pins_active", "soc/pinctrl/pwm0_0@0")):
            (self.tree / "__symbols__" / symbol).write_bytes(("/" + relative + "\0").encode())
            node = self.tree / relative
            node.mkdir(parents=True, exist_ok=True)
            (node / "status").write_bytes(b"okay\0")
        self.channel = self.tree / "soc/pwm0@2527010"
        self.group = self.tree / "soc/pinctrl/pwm0_0@0"
        (self.channel / "pinctrl-0").write_bytes(b"\0\0\0\x10")
        (self.channel / "pinctrl-names").write_bytes(b"active\0sleep\0")
        (self.group / "phandle").write_bytes(b"\0\0\0\x10")
        (self.group / "pins").write_bytes(b"PE3\0")
        (self.group / "function").write_bytes(b"pwm0_0\0")
        chip = self.pwm / "pwmchip7"
        (chip / "device").mkdir(parents=True)
        (chip / "device/of_node").symlink_to(self.tree / "soc/pwm@2527000", target_is_directory=True)
        (chip / "npwm").write_text("10")
        gpiochip = self.gpio / "gpiochip64"
        gpiochip.mkdir()
        for name, value in (("label", "2000000.pinctrl"), ("base", "64"), ("ngpio", "352")):
            (gpiochip / name).write_text(value)
        for name, value in (("DEVICE_TREE", self.tree), ("PWM_ROOT", self.pwm), ("GPIO_ROOT", self.gpio)):
            p = patch.object(fanctl, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_mapping_resolves_controller_not_enumeration(self):
        result = fanctl.Controller._pwm_readiness()
        self.assertEqual(result["state"], "runtime_available")
        pin, alternative = result["mapped_pins"]
        self.assertEqual(pin["id"], "orangepi-zero3w-pin21-pwm0-pe3")
        self.assertEqual((pin["chip"], pin["channel"]), (7, 0))
        self.assertEqual(pin["tach_gpio"], 64 + 128)
        self.assertFalse(alternative["ready"])
        self.assertFalse((self.pwm / "pwmchip7/pwm0").exists())

    def test_pb4_mux_selects_only_physical_pin7_on_shared_channel(self):
        (self.group / "pins").write_bytes(b"PB4\0")
        result = fanctl.Controller._pwm_readiness()
        self.assertEqual(result["state"], "runtime_available")
        pin21, pin7 = result["mapped_pins"]
        self.assertFalse(pin21["ready"])
        self.assertTrue(pin7["ready"])
        self.assertEqual(pin7["id"], "orangepi-zero3w-pin7-pwm0-pb4")
        self.assertEqual((pin7["chip"], pin7["channel"], pin7["gpio"]), (7, 0, 64 + 36))
        self.assertNotIn("tach_gpio", pin7)

    def test_disabled_channel_or_wrong_function_rejected(self):
        (self.channel / "status").write_bytes(b"disabled\0")
        self.assertFalse(fanctl.Controller._pwm_readiness()["mapped_pins"][0]["ready"])
        (self.channel / "status").write_bytes(b"okay\0")
        (self.group / "function").write_bytes(b"spi3\0")
        self.assertFalse(fanctl.Controller._pwm_readiness()["mapped_pins"][0]["ready"])

    def test_unknown_gpio_identity_does_not_guess_tach(self):
        (self.gpio / "gpiochip64/label").write_text("unverified")
        self.assertIsNone(fanctl.Controller._pwm_readiness()["mapped_pins"][0]["tach_gpio"])

    def test_unknown_board_cannot_borrow_orange_mapping(self):
        (self.tree / "compatible").write_bytes(b"other,board\0")
        result = fanctl.Controller._pwm_readiness()
        self.assertEqual(result["state"], "unsupported_board")
        self.assertFalse(any(pin["ready"] for pin in result["mapped_pins"]))

    def test_conflicting_model_and_ambiguous_controller_cannot_authorize_output(self):
        (self.tree / "model").write_bytes(b"Radxa ZERO 3W\0")
        self.assertEqual(fanctl.Controller._pwm_readiness()["state"], "unsupported_board")
        (self.tree / "model").write_bytes(b"Orange Pi Zero 3W\0")
        chip = self.pwm / "pwmchip8"
        (chip / "device").mkdir(parents=True)
        (chip / "device/of_node").symlink_to(self.tree / "soc/pwm@2527000", target_is_directory=True)
        (chip / "npwm").write_text("10")
        for pin in fanctl.Controller._pwm_readiness()["mapped_pins"]:
            self.assertFalse(pin["ready"])
            self.assertIsNone(pin["chip"])


if __name__ == "__main__":
    unittest.main()
