from functools import wraps
from importlib import import_module

from django.conf import settings
from django.http import Http404
from django.urls import path

from . import oauth
from .conf import is_enabled
from .views import McpView


def enabled_only(view):
    """Applies a disabling at once, the core only unmounts routes on restart."""

    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not is_enabled():
            raise Http404
        return view(request, *args, **kwargs)

    return wrapper


mcp_view = enabled_only(McpView.as_view())
resource_metadata = enabled_only(oauth.resource_metadata)
server_metadata = enabled_only(oauth.server_metadata)

urlpatterns = [
    path("", mcp_view),
    path("register", enabled_only(oauth.register)),
    path("authorize", enabled_only(oauth.authorize)),
    path("token", enabled_only(oauth.token)),
]

# The core imports this module while building its own urlpatterns, and only when
# the extension is enabled. These routes cannot live under /mcp/: APPEND_SLASH
# loses the body of a POST /mcp, and the discovery documents are at the root.
import_module(settings.ROOT_URLCONF).urlpatterns += [
    path("mcp", mcp_view),
    path(".well-known/oauth-protected-resource", resource_metadata),
    path(".well-known/oauth-protected-resource/<path:path>", resource_metadata),
    path(".well-known/oauth-authorization-server", server_metadata),
    path(".well-known/oauth-authorization-server/<path:path>", server_metadata),
]
