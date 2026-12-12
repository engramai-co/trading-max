import json

import pytest

from tools import design_tokens as tokens


def test_utility_and_asset_modes_are_repeatable(tmp_path):
    for path in (tokens.SOURCE, tokens.WEB):
        (tmp_path / path).parent.mkdir(parents=True)
        (tmp_path / path).write_bytes((tokens.ROOT / path).read_bytes())
    tokens.generate(tmp_path, check=False)
    tokens.generate(tmp_path, check=True)
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    tokens.generate(tmp_path, check=False)
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    css = (tmp_path / tokens.WEB).read_text()
    assert "--color-gain: var(--gain);" in css
    assert "--world-land: var(--heat-base);" in css
    for name, expected in (("gain", ["2f7a49", "78cf91"]), ("world-land", ["f4f4f5", "232327"])):
        asset = tmp_path / tokens.ASSETS / f"{name}.colorset/Contents.json"
        light, dark = json.loads(asset.read_text())["colors"]
        assert "appearances" not in light
        assert dark["appearances"][0]["value"] == "dark"
        for entry, rgb in zip((light, dark), expected, strict=True):
            channels = entry["color"]["components"]
            assert "".join(channels[key][2:].lower() for key in ("red", "green", "blue")) == rgb
            assert f"#{rgb}" in css
    asset.write_text("{}")
    with pytest.raises(SystemExit, match="Drift"):
        tokens.generate(tmp_path, check=True)
    tokens.generate(tmp_path, check=False)
    (tmp_path / tokens.WEB).write_text(css.replace("--gain: #2f7a49;", "--gain: #000000;"))
    with pytest.raises(SystemExit, match="Drift"):
        tokens.generate(tmp_path, check=True)


def test_missing_mode_and_cyclic_alias_are_rejected():
    data = json.loads((tokens.ROOT / tokens.SOURCE).read_text())
    css = (tokens.ROOT / tokens.WEB).read_text()
    data["dark"]["heat-base"]["$value"] = "{dark.world-land}"
    with pytest.raises(ValueError, match="cyclic"):
        tokens.render(data, css)
    del data["dark"]["heat-base"]
    with pytest.raises(ValueError, match="same colors"):
        tokens.render(data, css)
