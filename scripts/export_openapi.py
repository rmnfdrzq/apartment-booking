"""Export the combined public OpenAPI specification.

Each service generates its own schema; the gateway publishes the union so that
clients still see one complete API after the backend split.
"""

import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services" / "apartments-service"))
sys.path.insert(0, str(ROOT / "services" / "bookings-service"))
sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402

from apartments_service.main import app as apartments_app  # noqa: E402
from bookings_service.main import app as bookings_app  # noqa: E402


def _merge_schemas(target: dict[str, Any], source: dict[str, Any]) -> None:
    target_schemas = target.setdefault("components", {}).setdefault("schemas", {})
    for name, schema in source.get("components", {}).get("schemas", {}).items():
        target_schemas.setdefault(name, schema)


def build_public_spec() -> dict[str, Any]:
    """Merge both service specs into the frozen public contract."""
    spec = apartments_app.openapi()
    bookings = bookings_app.openapi()

    spec["paths"].update(bookings["paths"])
    _merge_schemas(spec, bookings)

    tags = {tag["name"]: tag for tag in spec.get("tags", [])}
    for tag in bookings.get("tags", []):
        tags.setdefault(tag["name"], tag)
    spec["tags"] = list(tags.values())

    spec["info"]["title"] = "Apartment Booking API"
    spec["info"]["description"] = (
        "A headless RESTful API for managing apartments, bookings, date-range "
        "availability, and preventing overlapping reservations."
    )
    return spec


def export_openapi() -> tuple[Path, Path]:
    """Generate and write the combined OpenAPI JSON and YAML files to docs/."""
    docs_dir = ROOT / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)

    schema = build_public_spec()

    json_path = docs_dir / "openapi.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(schema, f, indent=2)

    yaml_path = docs_dir / "openapi.yaml"
    with open(yaml_path, "w", encoding="utf-8") as f:
        yaml.dump(schema, f, sort_keys=False, allow_unicode=True)

    return json_path, yaml_path


if __name__ == "__main__":
    j, y = export_openapi()
    print(f"Successfully exported OpenAPI specification to:\n  - {j}\n  - {y}")
