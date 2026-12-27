from __future__ import annotations

import json
from typing import Any

from app.config import Settings


def load_catalog(settings: Settings) -> dict[str, Any]:
    path = settings.agent_tests_json if settings.agent_tests_json.is_file() else settings.default_tests_json
    return json.loads(path.read_text(encoding="utf-8"))
