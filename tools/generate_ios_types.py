"""Generate the iOS snapshot reader's Swift projections from the checked Hub contract."""

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "apps/ios/HubModels.swift"
PROJECTIONS = {
    "DeviceRegistration": None,
    "IssuedSession": None,
    "DeviceSession": None,
    "ActiveSessions": None,
    "SnapshotManifest": ("runId", "createdAt"),
    "DashboardLensV2": (
        "runId",
        "view",
        "generatedAt",
        "brokerAsOf",
        "citedAccount",
        "holdings",
        "positionAsOf",
        "totalInvestedGbp",
        "totalUnrealizedPnlGbp",
    ),
    "CitedAccountBalance": None,
    "ObservedHolding": None,
    "IndexMarket": ("scope", "quotes"),
    "IndexQuote": ("index", "level", "change", "sessionDate"),
    "IndexIdentity": ("id", "name", "kind"),
}


def swift_type(field: dict) -> str:
    if "anyOf" in field:
        (value,) = (option for option in field["anyOf"] if option.get("type") != "null")
        return swift_type(value) + "?"
    if "$ref" in field:
        name = field["$ref"].split("/")[-1]
        if name not in PROJECTIONS:
            raise ValueError(f"Missing Swift projection for {name}")
        return name
    if field["type"] == "array":
        return f"[{swift_type(field['items'])}]"
    if field["type"] == "object":
        return f"[String: {swift_type(field['additionalProperties'])}]"
    return {"number": "Decimal", "boolean": "Bool", "string": "String"}[field["type"]]


def render() -> str:
    contract = json.loads((ROOT / "contracts/openapi.json").read_text(encoding="utf-8"))
    schemas = contract["components"]["schemas"]
    lines = ["import Foundation"]
    for name, projection in PROJECTIONS.items():
        schema = schemas[name]
        fields = schema["properties"]
        protocol = "Encodable" if name == "DeviceRegistration" else "Decodable"
        lines.extend(("", f"struct {name}: {protocol} {{"))
        for key in projection or fields:
            kind = swift_type(fields[key])
            if key not in schema["required"] and not kind.endswith("?"):
                kind += "?"
            lines.append(f"    let {key}: {kind}")
        lines.append("}")
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    OUTPUT.write_text(render(), encoding="utf-8")
