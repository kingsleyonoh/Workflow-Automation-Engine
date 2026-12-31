"""Check resolved Compose settings without printing the configuration."""

import json
import sys
from urllib.parse import parse_qsl, unquote, urlsplit


def legacy_mode(config: dict) -> bool:
    for name in ("app", "worker"):
        env = config["services"][name]["environment"]
        settings = {key.lower(): value for key, value in env.items()}
        if len(settings) != len(env):
            return False
        mode = str(settings.get("tenant_rls_enabled", "false")).strip().lower()
        if mode not in {"0", "false", "no", "off"}:
            return False
        url = urlsplit(settings["database_url"])
        if url.scheme not in {"postgresql", "postgresql+asyncpg", "postgres"}:
            return False
        if not url.hostname or not url.username:
            return False
        if any(
            key.lower() in {"user", "username", "options", "service"}
            for key, _ in parse_qsl(url.query, keep_blank_values=True)
        ):
            return False
        if unquote(url.username) == "workflow_runtime":
            return False
    return True


if __name__ == "__main__":
    try:
        allowed = legacy_mode(json.load(sys.stdin))
    except (AttributeError, KeyError, TypeError, ValueError):
        allowed = False
    sys.exit(0 if allowed else 1)
