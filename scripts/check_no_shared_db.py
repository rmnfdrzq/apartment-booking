"""Fail when a service reaches into another service's code or database.

Run in CI and locally after the split. Exit code 0 means the services are
independent; exit code 1 lists the violations.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SERVICES = ROOT / "services"

# table/package names owned by the other service
OWNERSHIP = {
    "apartments-service": {
        "foreign_package": "bookings_service",
        "foreign_tables": ("bookings", "outbox_events_bookings"),
    },
    "bookings-service": {
        "foreign_package": "apartments_service",
        "foreign_tables": ("apartments", "booking_occupancy"),
    },
}

# Modules that may legitimately mention both tables because they are shared contracts.
IGNORED_PARTS = {"tests", "migrations", "__pycache__"}


def service_files(service: str) -> list[Path]:
    base = SERVICES / service
    if not base.is_dir():
        return []
    return [
        path
        for path in base.rglob("*.py")
        if not any(part in IGNORED_PARTS for part in path.parts)
    ]


def check_service(service: str, rules: dict[str, object]) -> list[str]:
    violations: list[str] = []
    foreign_package = str(rules["foreign_package"])
    foreign_tables = tuple(rules["foreign_tables"])  # type: ignore[arg-type]
    package_re = re.compile(rf"\b(from|import)\s+{re.escape(foreign_package)}\b")
    table_res = {
        table: re.compile(rf"[\"']{re.escape(table)}[\"']") for table in foreign_tables
    }

    for path in service_files(service):
        text = path.read_text()
        rel = path.relative_to(ROOT)
        if package_re.search(text):
            violations.append(f"{rel}: imports the other service's package ({foreign_package})")
        for table, pattern in table_res.items():
            if pattern.search(text):
                violations.append(f"{rel}: references the other service's table ({table})")
    return violations


def main() -> int:
    if not SERVICES.is_dir():
        print("services/ does not exist yet; nothing to check")
        return 0

    all_violations: list[str] = []
    for service, rules in OWNERSHIP.items():
        all_violations.extend(check_service(service, rules))

    if all_violations:
        print("Shared-database/code coupling detected:")
        for violation in all_violations:
            print(f"  - {violation}")
        return 1

    print("OK: no cross-service imports or table references")
    return 0


if __name__ == "__main__":
    sys.exit(main())
