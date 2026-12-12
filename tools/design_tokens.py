"""Generate the shared web and iOS color palette and detect drift."""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = Path("apps/web/app/shadcn-theme.css")
ASSETS = Path("apps/ios/Resources/TradingMaxColors.xcassets")
SOURCE = Path("design/colors.tokens.json")
MODES = ("light", "dark")
INFO = {"author": "xcode", "version": 1}


def resolve(group: dict, mode: str, name: str, trail: tuple[str, ...] = ()) -> str:
    if name in trail or name not in group:
        raise ValueError(f"cyclic or missing alias in {mode}: {(*trail, name)}")
    value = group[name]["$value"]
    if isinstance(value, str):
        match = re.fullmatch(r"\{" + mode + r"\.([a-z0-9-]+)\}", value)
        if not match:
            raise ValueError(f"invalid alias {value}")
        return resolve(group, mode, match[1], (*trail, name))
    rgb = value["components"]
    if (
        value["colorSpace"] != "srgb"
        or value.get("alpha", 1) != 1
        or len(rgb) != 3
        or any(type(x) not in (int, float) or not 0 <= x <= 1 for x in rgb)
    ):
        raise ValueError(f"expected opaque sRGB color for {name}")
    return bytes(round(x * 255) for x in rgb).hex()


def color_set(colors: dict[str, str]) -> dict:
    variants = []
    for mode, rgb in colors.items():
        channels = dict(zip(("red", "green", "blue"), re.findall("..", rgb), strict=True))
        channels = {key: f"0x{value.upper()}" for key, value in channels.items()}
        entry = {
            "idiom": "universal",
            "color": {"color-space": "srgb", "components": {**channels, "alpha": "1.000"}},
        }
        if mode == "dark":
            entry["appearances"] = [{"appearance": "luminosity", "value": "dark"}]
        variants.append(entry)
    return {"colors": variants, "info": INFO}


def render(data: dict, css: str) -> dict[Path, str]:
    if (
        data.get("$type") != "color"
        or not data.get("light")
        or data["light"].keys() != data.get("dark", {}).keys()
    ):
        raise ValueError("light and dark must define the same colors")
    names = data["light"]
    utilities = data["$extensions"]["co.engramai.trading-max"]["utilities"]
    if set(utilities) - names.keys() or len(set(utilities)) != len(utilities):
        raise ValueError("unknown or duplicate Tailwind color")
    if any(not re.fullmatch("[a-z][a-z0-9-]*", name) for name in names):
        raise ValueError("invalid color name")

    def section(start: str, end: str, body: str) -> str:
        offset = css.index(start) + len(start)
        return css[:offset] + body + css[css.index(end, offset) :]

    css = section(
        "@theme inline {\n  --animate-sync-indeterminate: tm-sync-indeterminate 1.5s linear infinite;\n",
        "}\n",
        "".join(f"  --color-{name}: var(--{name});\n" for name in utilities),
    )
    resolved = {name: {mode: resolve(data[mode], mode, name) for mode in MODES} for name in names}
    for mode in MODES:
        lines = []
        for name in names:
            raw = data[mode][name]["$value"]
            value = (
                "var(--" + raw.split(".")[1][:-1] + ")"
                if isinstance(raw, str)
                else "#" + resolved[name][mode]
            )
            lines.append(f"    --{name}: {value};\n")
        css = section(
            f'  html[data-tm-color-scheme="{mode}"] {{\n', "    --scrollbar-track:", "".join(lines)
        )

    output = {WEB: css, ASSETS / "Contents.json": json.dumps({"info": INFO}, indent=2) + "\n"}
    for name, colors in resolved.items():
        output[ASSETS / f"{name}.colorset/Contents.json"] = (
            json.dumps(color_set(colors), indent=2) + "\n"
        )
    return output


def generate(root: Path, *, check: bool) -> None:
    output = render(json.loads((root / SOURCE).read_text()), (root / WEB).read_text())
    stale = {
        p.relative_to(root) for p in (root / ASSETS).glob("*.colorset/Contents.json")
    } - output.keys()
    changed = [
        p
        for p, text in output.items()
        if not (root / p).is_file() or (root / p).read_bytes() != text.encode()
    ]
    if check:
        if changed or stale:
            raise SystemExit(
                f"Run python tools/design_tokens.py. Drift in {sorted(stale | set(changed))}"
            )
        return
    for path in changed:
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(output[path].encode())
    for path in stale:
        (root / path).unlink()
        (root / path).parent.rmdir()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    generate(ROOT, check=parser.parse_args().check)
