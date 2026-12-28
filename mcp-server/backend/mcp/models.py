from django.conf import settings
from django.db import models


class AuthorizationCode(models.Model):
    """
    One pending OAuth authorization, deleted when exchanged for a token.

    In database because the backend runs several processes; only hashes of the
    code and of the client are kept.
    """

    code_hash = models.CharField(max_length=64, primary_key=True)
    client_hash = models.CharField(max_length=64)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    redirect_uri = models.TextField()
    code_challenge = models.CharField(max_length=43)
    expires_at = models.DateTimeField()

    class Meta:
        # The console only lists the standard prefixes. The core migrate command
        # grants view_* to "user", and view_* and add_* to the administrators.
        default_permissions = ()
        permissions = [
            ("view_mcp", "Can use the MCP server"),
            ("add_mcp", "Can connect an AI client to the MCP server"),
        ]
