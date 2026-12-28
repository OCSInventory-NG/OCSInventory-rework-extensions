import logging

from django.apps import AppConfig

logger = logging.getLogger("extensions.mcp")


class McpConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "extensions.mcp"
    verbose_name = "MCP Server"

    def ready(self):
        try:
            from extensions.mcp.oauth import wrap_sso_views

            wrap_sso_views()
        except Exception:
            logger.exception("mcp extension failed to initialize.")
