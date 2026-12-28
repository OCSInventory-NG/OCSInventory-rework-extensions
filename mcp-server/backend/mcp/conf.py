import json
import re
from pathlib import Path

from extension.models import Extension

CONFIG = json.loads((Path(__file__).resolve().parent / "config.json").read_text())


def is_enabled():
    return Extension.objects.filter(django_app="mcp", enabled=True).exists()


def base_url(request):
    """
    Public URL of the backend, including the prefix a reverse proxy strips.

    The X-Forwarded-* headers are only ever used to build URLs sent back to the
    caller who supplied them, so trusting them gives that caller nothing.
    """
    if CONFIG["public_url"]:
        return CONFIG["public_url"].rstrip("/")

    def forwarded(name, pattern, default):
        value = request.headers.get(f"X-Forwarded-{name}", "").split(",")[0].strip()
        return value if re.fullmatch(pattern, value) else default

    scheme = forwarded("Proto", r"https?", request.scheme)
    host = forwarded("Host", r"[\w.\-]+(:\d+)?|\[[\da-fA-F:]+\](:\d+)?", None)
    prefix = forwarded("Prefix", r"(/[\w.\-]+)+/?", "").rstrip("/")
    return f"{scheme}://{host or request.get_host()}{prefix}"


def resource_url(request):
    """URL of the MCP endpoint, also used as the OAuth issuer identifier."""
    return f"{base_url(request)}/mcp"
