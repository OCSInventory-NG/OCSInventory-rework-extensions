"""Stateless Streamable HTTP endpoint: one JSON-RPC message per POST."""

import json
from urllib.parse import urlsplit

from django.http import HttpResponse
from knox.auth import TokenAuthentication
from rest_framework.authentication import get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from .conf import base_url
from .oauth import LOOPBACK_HOSTS
from .tools import INSTRUCTIONS, TOOLS, call_tool

SERVER_INFO = {"name": "ocs-inventory", "version": "1.0.0"}
CAPABILITIES = {"tools": {}}

# Since 2026-07-28 there is no handshake: each request carries its version in
# params._meta. Older clients open with "initialize".
MODERN_VERSIONS = ["2026-07-28"]
LEGACY_VERSIONS = ["2025-11-25", "2025-06-18"]
META = "io.modelcontextprotocol/"

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
HEADER_MISMATCH = -32020
UNSUPPORTED_VERSION = -32022


class McpError(Exception):
    def __init__(self, code, message, status=400, data=None):
        super().__init__(message)
        self.code, self.status, self.data = code, status, data


class McpTokenAuthentication(TokenAuthentication):
    """OCS tokens, sent as 'Bearer' by MCP clients and 'Token' everywhere else."""

    def authenticate(self, request):
        auth = get_authorization_header(request).split()
        if not auth or auth[0].lower() not in (b"bearer", b"token"):
            return None
        if len(auth) != 2 or not auth[1].isascii():
            raise AuthenticationFailed("Invalid token header.")
        return self.authenticate_credentials(auth[1])

    def authenticate_header(self, request):
        public = urlsplit(base_url(request))
        return (
            f'Bearer resource_metadata="{public.scheme}://{public.netloc}'
            f'/.well-known/oauth-protected-resource{public.path}/mcp"'
        )


class CanUseMcp(BasePermission):
    message = "This OCS account may not use the MCP server (permission view_mcp)."

    def has_permission(self, request, view):
        return request.user.has_perm("mcp.view_mcp")


def _check_origin(request):
    """Refuse web pages of other sites, see DNS rebinding in the MCP spec."""
    origin = request.headers.get("Origin")
    if origin is None:
        return
    try:
        given = urlsplit(origin)
        local = given.hostname in LOOPBACK_HOSTS
    except ValueError:
        given, local = None, False
    public = urlsplit(base_url(request))
    if not local and (
        given is None or (given.scheme, given.netloc) != (public.scheme, public.netloc)
    ):
        raise McpError(INVALID_REQUEST, "Origin not allowed", status=403)


def _check_version(request, method, params):
    """Returns True for a client of the current protocol, False for an older one."""
    header = request.headers.get("MCP-Protocol-Version")
    meta = params.get("_meta")
    version = meta.get(f"{META}protocolVersion") if isinstance(meta, dict) else None
    if version is None and header not in MODERN_VERSIONS:
        # the header only exists after "initialize"
        if header is not None and header not in LEGACY_VERSIONS:
            raise _unsupported(header)
        return False
    if version is None:
        raise McpError(INVALID_PARAMS, f"Missing _meta {META}protocolVersion")
    if header != version:
        raise McpError(HEADER_MISMATCH, "MCP-Protocol-Version differs from the body")
    if version not in MODERN_VERSIONS:
        raise _unsupported(version)
    if request.headers.get("Mcp-Method") != method:
        raise McpError(HEADER_MISMATCH, "Mcp-Method differs from the body")
    if method == "tools/call" and request.headers.get("Mcp-Name") != params.get("name"):
        raise McpError(HEADER_MISMATCH, "Mcp-Name differs from the body")
    if not isinstance(meta.get(f"{META}clientCapabilities"), dict):
        raise McpError(INVALID_PARAMS, f"Missing _meta {META}clientCapabilities")
    return True


def _unsupported(version):
    return McpError(
        UNSUPPORTED_VERSION,
        "Unsupported protocol version",
        data={
            "supported": MODERN_VERSIONS + LEGACY_VERSIONS,
            "requested": str(version)[:50],
        },
    )


def _dispatch(request, method, params, modern):
    if method == "tools/list":
        tools = [entry["definition"] for entry in TOOLS.values()]
        return {"tools": tools, "ttlMs": 300_000, "cacheScope": "private"}
    if method == "tools/call":
        name, arguments = params.get("name"), params.get("arguments") or {}
        if not isinstance(name, str) or name not in TOOLS:
            raise McpError(INVALID_PARAMS, "Unknown tool", status=200)
        return call_tool(request.user, name, arguments)
    if modern and method == "server/discover":
        return {
            "supportedVersions": MODERN_VERSIONS,
            "capabilities": CAPABILITIES,
            "instructions": INSTRUCTIONS,
            "ttlMs": 300_000,
            "cacheScope": "private",
        }
    if not modern and method == "initialize":
        version = params.get("protocolVersion")
        return {
            "protocolVersion": (
                version if version in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
            ),
            "capabilities": CAPABILITIES,
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    if not modern and method == "ping":
        return {}
    # Older clients read a 404 as a lost session
    raise McpError(METHOD_NOT_FOUND, "Method not found", status=404 if modern else 200)


class McpView(APIView):
    authentication_classes = [McpTokenAuthentication]
    permission_classes = [IsAuthenticated, CanUseMcp]
    renderer_classes = [JSONRenderer]

    def post(self, request):
        message_id = None
        try:
            _check_origin(request)
            try:
                message = json.loads(request.body)
            except (ValueError, RecursionError):
                raise McpError(PARSE_ERROR, "Invalid JSON")
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise McpError(INVALID_REQUEST, "Expected one JSON-RPC 2.0 message")
            method, params = message.get("method"), message.get("params") or {}
            if "id" not in message or method is None:
                # a notification, or a response: nothing to do in a stateless server
                return HttpResponse(status=202)
            message_id = message["id"]
            if not isinstance(method, str) or not isinstance(params, dict):
                raise McpError(INVALID_REQUEST, "Invalid method or params")
            modern = _check_version(request, method, params)
            result = _dispatch(request, method, params, modern)
        except McpError as error:
            body = {"code": error.code, "message": str(error)}
            if error.data:
                body["data"] = error.data
            return Response(
                {"jsonrpc": "2.0", "id": message_id, "error": body},
                status=error.status,
            )
        if modern:
            result = {
                "resultType": "complete",
                "_meta": {f"{META}serverInfo": SERVER_INFO},
                **result,
            }
        return Response({"jsonrpc": "2.0", "id": message_id, "result": result})
