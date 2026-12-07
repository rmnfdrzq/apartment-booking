"""Static checks for the frontend container: it must remain topology-agnostic."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PUBLIC = ROOT / "frontend" / "public"


def test_index_page_and_assets_exist() -> None:
    index = (PUBLIC / "index.html").read_text()
    assert "<!DOCTYPE html>" in index
    assert "Apartment Booking" in index
    assert 'id="search-form"' in index
    assert (PUBLIC / "static" / "app.js").is_file()
    assert (PUBLIC / "static" / "styles.css").is_file()
    assert "--primary:" in (PUBLIC / "static" / "styles.css").read_text()


def test_frontend_calls_only_relative_api_urls() -> None:
    """The browser must not know service names, ports, or the backend split."""
    app_js = (PUBLIC / "static" / "app.js").read_text()
    absolute = re.findall(r"fetch\(\s*['\"]https?://", app_js)
    assert absolute == []
    assert re.search(r"fetch\(\s*url", app_js)


def test_frontend_has_no_backend_service_names() -> None:
    app_js = (PUBLIC / "static" / "app.js").read_text()
    for name in ("apartments-service", "bookings-service", ":8000", "/internal"):
        assert name not in app_js
