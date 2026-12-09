"""Read live header pinmux and PWM controllers without claiming a channel or GPIO."""
from pathlib import Path


PROFILE = "radxa-zero3-armbian-rk35xx-pwm.v1"
ORANGE_PROFILE = "orangepi-zero3w-armbian-sun60iw2-pwm.v1"
PIN_OVERLAYS = {
    "radxa-zero3w-pin21-pwm12-m1": (21, "PWM12_M1", "pwm12", "pwm12m1_pins", "rk3568-pwm12-m1"),
    "radxa-zero3w-pin24-pwm13-m1": (24, "PWM13_M1", "pwm13", "pwm13m1_pins", "rk3568-pwm13-m1"),
}
ORANGE_PINS = {
    "orangepi-zero3w-pin21-pwm0-pe3": (21, "PWM0_PE3", "pwm0_0", "pwm0_0_pins_active", "sun60i-a733-pwm0-pe3"),
    "orangepi-zero3w-pin7-pwm0-pb4": (7, "PWM0_PB4", "pwm0_0", "pwm0_0_pins_active", "sun60i-a733-pwm0-pb4"),
}
ORANGE_PWM_LINES = {
    "orangepi-zero3w-pin21-pwm0-pe3": ("PE3", 131),
    "orangepi-zero3w-pin7-pwm0-pb4": ("PB4", 36),
}


def is_zero3w(model, compatible):
    name = "".join(c for c in model.lower() if c.isalnum())
    ids = {c.lower() for c in compatible}
    if "radxazero3e" in name or any("zero3e" in c.replace("-", "") for c in ids):
        return False
    boards = {"radxa,zero3", "radxa,zero3-aic8800ds2", "radxa,zero-3w"}
    return ("rockchip,rk3566" in ids and bool(ids & boards)) if ids else name == "radxazero3w"


def board_profile(model, compatible):
    if "xunlong,orangepi-zero3w" in compatible:
        if any(item.startswith("radxa,") for item in compatible) or (model and model.casefold() != "orange pi zero 3w"):
            return None
        return ORANGE_PROFILE
    return PROFILE if is_zero3w(model, compatible) else None


def read_text(path, default=""):
    try:
        return path.read_bytes().decode("utf-8", "replace").strip("\0\n\r ")
    except OSError:
        return default


def symbol_node(tree, symbols, name):
    rel = read_text(symbols / name)
    if not rel.startswith("/") or ".." in Path(rel).parts:
        return None
    return tree / rel.lstrip("/")


def gpio_number(root, label, offset):
    matches = []
    for chip in root.glob("gpiochip*"):
        try:
            base = int((chip / "base").read_text())
            if (base >= 0 and (chip / "label").read_text().strip() == label
                    and int((chip / "ngpio").read_text()) > offset):
                matches.append(base + offset)
        except (OSError, ValueError):
            continue
    return matches[0] if len(matches) == 1 else None


def orange_tach_fields(pin_id, gpio_root):
    """Preserve the original pin 21 diagnostics. HAT bindings resolve FG via their catalog."""
    if pin_id == "orangepi-zero3w-pin21-pwm0-pe3":
        return {"tach_header_pin": 24, "tach_line": "PE0",
                "tach_gpio": gpio_number(gpio_root, "2000000.pinctrl", 128)}
    return {}


def controllers(pwm_root):
    result = []
    for path in pwm_root.glob("pwmchip*"):
        try:
            chip = int(path.name[7:])
            node = (path / "device/of_node").resolve(strict=True)
            result.append({"chip": chip, "of_node": str(node), "of_name": read_text(node / "name", node.name),
                           "device": (path / "device").resolve().name, "npwm": int((path / "npwm").read_text()),
                           "exported": (path / "pwm0").exists()})
        except (OSError, ValueError, RuntimeError):
            continue
    return sorted(result, key=lambda item: item["chip"])


def tree_mapping(pin_id, tree, symbols, chips):
    orange = pin_id in ORANGE_PINS
    _, _, ctrl, group, _ = (ORANGE_PINS if orange else PIN_OVERLAYS)[pin_id]
    channel = symbol_node(tree, symbols, ctrl)
    pinctrl = symbol_node(tree, symbols, group)
    parent = symbol_node(tree, symbols, "pwm0") if orange else channel
    if not all(node and node.is_dir() for node in (parent, channel, pinctrl)):
        return {"compatible": False, "ready": False, "reason": "设备树缺少该 PWM 控制器或 pinmux 符号"}
    try:
        ref = (pinctrl / "phandle").read_bytes()
        refs = (channel / "pinctrl-0").read_bytes()
        active = (read_text(channel / "status", "okay") in ("ok", "okay")
                  and read_text(channel / "pinctrl-names").split("\0")[0] == "active"
                  and len(ref) == 4 and len(refs) % 4 == 0
                  and ref in [refs[i:i + 4] for i in range(0, len(refs), 4)])
        if orange:
            active = (active and read_text(parent / "status") in ("ok", "okay")
                      and read_text(pinctrl / "pins") == ORANGE_PWM_LINES[pin_id][0]
                      and read_text(pinctrl / "function") == "pwm0_0")
    except OSError:
        active = False
    matching = [chip for chip in chips if chip["of_node"] == str(parent.resolve())]
    controller = matching[0] if len(matching) == 1 else None
    ready = bool(active and controller and controller["npwm"] > 0)
    return {"compatible": True, "ready": ready, "pinctrl_active": active, "controller": controller,
            "controller_path": str(channel), "reason": "" if ready else
            ("PWM pinmux 尚未生效" if not active else "PWM 控制器映射尚未唯一核实")}


def probe(*, tree_root, pwm_root, gpio_root, model_file=None):
    tree, pwm, gpio = Path(tree_root), Path(pwm_root), Path(gpio_root)
    compatible = list(filter(None, read_text(tree / "compatible").split("\0")))
    model = read_text(Path(model_file) if model_file else tree / "model")
    profile = board_profile(model, compatible)
    orange = profile == ORANGE_PROFILE
    chips = controllers(pwm)
    pins = []
    if profile:
        for identifier, (number, function, *_) in (ORANGE_PINS if orange else PIN_OVERLAYS).items():
            mapping = tree_mapping(identifier, tree, tree / "__symbols__", chips)
            chip = mapping.get("controller") or {}
            label, offset = (("2000000.pinctrl", ORANGE_PWM_LINES[identifier][1])
                             if orange else ("gpio4", 22 if number == 24 else 21))
            line = gpio_number(gpio, label, offset)
            pin = {"id": identifier, "pin": number, "function": function, "label": f"pin {number} · {function}",
                   "gpio": line, "chip": chip.get("chip"), "device": chip.get("device"), "channel": 0,
                   "registered": bool(chip), "exported": chip.get("exported", False),
                   "ready": mapping["ready"], "pinctrl_active": mapping.get("pinctrl_active", False)}
            if orange:
                pin.update(orange_tach_fields(identifier, gpio))
            pins.append(pin)
    ready = any(p["ready"] for p in pins)
    if not profile:
        state, reason = "unsupported_board", "未识别受支持的主控"
    elif ready:
        state, reason = "runtime_available", "PWM 引脚已就绪"
    else:
        state, reason = "overlay_required", "PWM 控制器或引脚复用尚未就绪"
    # The original fan socket has its own Radxa profile ID. Setup uses PROFILE.
    return {"profile": "radxa-zero3w-rk3566-pwm.v1" if profile == PROFILE else profile,
            "board": model, "compatible": compatible, "controllers": chips, "channels": [], "mapped_pins": pins,
            "state": state, "overlay_supported": False, "hint": "", "reason": reason}
