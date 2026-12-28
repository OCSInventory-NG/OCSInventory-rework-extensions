"""
Minimal OAuth 2.1 authorization server for MCP clients: public clients, PKCE
S256, authorization code only. The access token is a standard OCS (knox) token.
"""

import json
import re
import secrets
import time
from base64 import b64encode, urlsafe_b64encode
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from auth.auth_view.auth_views import CallbackView, SSOStartView
from django.contrib.auth import authenticate, login, logout
from django.core import signing
from django.http import Http404, HttpResponse, JsonResponse
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import render
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.decorators import decorator_from_middleware
from django.utils.encoding import iri_to_uri
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST
from knox.crypto import hash_token
from knox.models import AuthToken
from knox.settings import knox_settings

from .conf import base_url, is_enabled, resource_url
from .models import AuthorizationCode

CLIENT_SALT = "extensions.mcp.client"
CODE_LIFETIME = timedelta(minutes=1)
SSO_SESSION_KEY = "mcp_sso"
SSO_LIFETIME = 600
CONNECT_PERMISSIONS = ("mcp.view_mcp", "mcp.add_mcp")
# Inlined in the page: the static files of extensions are not served
LOGO = b64encode((Path(__file__).resolve().parent / "logo.png").read_bytes()).decode()

LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")
# Desktop clients whose scheme is not a reverse domain name. An allowlist: some
# schemes run code in the browser or start a program on the user's machine.
APP_SCHEMES = ("claude", "cursor", "vscode", "vscode-insiders", "windsurf")


class OAuthError(Exception):
    def __init__(self, code, description):
        super().__init__(description)
        self.code = code


def _digest(value):
    return sha256(value.encode()).hexdigest()


def _error(error, status=400):
    return JsonResponse(
        {"error": error.code, "error_description": str(error)}, status=status
    )


# --- Discovery ---------------------------------------------------------------


def _check_metadata_path(request, path):
    if path and f"/{path.rstrip('/')}" != urlsplit(resource_url(request)).path:
        raise Http404


@require_GET
@never_cache
def resource_metadata(request, path=""):
    _check_metadata_path(request, path)
    resource = resource_url(request)
    return JsonResponse(
        {
            "resource": resource,
            "resource_name": "OCS Inventory",
            "authorization_servers": [resource],
            "bearer_methods_supported": ["header"],
        }
    )


@require_GET
@never_cache
def server_metadata(request, path=""):
    _check_metadata_path(request, path)
    issuer = resource_url(request)
    return JsonResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": f"{issuer}/authorize",
            "token_endpoint": f"{issuer}/token",
            "registration_endpoint": f"{issuer}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code"],
            "token_endpoint_auth_methods_supported": ["none"],
            "code_challenge_methods_supported": ["S256"],
            "authorization_response_iss_parameter_supported": True,
        }
    )


# --- Client registration -----------------------------------------------------


def _is_loopback(parts):
    return parts.scheme == "http" and parts.hostname in LOOPBACK_HOSTS


def is_acceptable_redirect_uri(uri):
    if not isinstance(uri, str) or not re.fullmatch(r"[!-~]+", uri):
        return False
    if any(char in uri for char in '\\"<>#'):
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # raises on an invalid port
    except ValueError:
        return False
    if "@" in parts.netloc:
        return False
    if parts.scheme in ("http", "https"):
        return bool(parts.hostname) and (parts.scheme == "https" or _is_loopback(parts))
    return "." in parts.scheme or parts.scheme in APP_SCHEMES


def _matches(uri, registered):
    if uri == registered:
        return True
    given, known = urlsplit(uri), urlsplit(registered)
    # RFC 8252: a native client listens on whatever port is free
    return (
        _is_loopback(given)
        and _is_loopback(known)
        and given._replace(netloc=given.hostname)
        == known._replace(netloc=known.hostname)
    )


@csrf_exempt
@require_POST
@never_cache
def register(request):
    """
    Dynamic client registration. Nothing is stored: the client_id is the signed
    registration itself, so anonymous callers cannot fill the database.
    """
    try:
        data = json.loads(request.body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        return _error(OAuthError("invalid_client_metadata", "Expected a JSON object"))
    uris = data.get("redirect_uris")
    # The client_id travels in URLs: uWSGI refuses requests above 4 KB by default
    if (
        not isinstance(uris, list)
        or not uris
        or not all(map(is_acceptable_redirect_uri, uris))
        or sum(map(len, uris)) > 1000
    ):
        return _error(
            OAuthError(
                "invalid_redirect_uri",
                "redirect_uris must be https, http on a loopback host, or a known "
                "application scheme, 1000 characters in total at most",
            )
        )
    name = str(data.get("client_name") or "")[:100]
    # drops the invisible characters able to reorder the consent screen
    name = "".join(filter(str.isprintable, name)).strip() or "Unnamed client"
    client_id = signing.dumps([name, uris], salt=CLIENT_SALT, compress=True)
    return JsonResponse(
        {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": name,
            "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
        },
        status=201,
    )


# --- Authorization -----------------------------------------------------------


class PublicOriginCsrfMiddleware(CsrfViewMiddleware):
    """
    Same checks as the core, with the Origin compared to the public URL: behind
    a TLS proxy Django believes it is served over http and refuses every form.
    """

    def _origin_verified(self, request):
        public = urlsplit(base_url(request))
        return request.META["HTTP_ORIGIN"] == f"{public.scheme}://{public.netloc}"


def _check_resource(request, params):
    resource = params.get("resource")
    if resource and resource.rstrip("/") != resource_url(request):
        raise OAuthError("invalid_target", "The resource is not this MCP server")


def _authorization_request(request):
    """
    Validated parameters of the authorization URL.

    Errors are shown on the page and never redirected: anybody can register a
    client, redirecting without a user action would make an open redirector.
    """
    params = request.GET
    client_id = params.get("client_id", "")
    try:
        name, uris = signing.loads(client_id, salt=CLIENT_SALT)
    except signing.BadSignature:
        raise OAuthError("invalid_client", "Unknown client, register it again")
    redirect_uri = params.get("redirect_uri", "")
    if not is_acceptable_redirect_uri(redirect_uri) or not any(
        _matches(redirect_uri, uri) for uri in uris
    ):
        raise OAuthError("invalid_request", "redirect_uri is not registered")
    if params.get("response_type") != "code":
        raise OAuthError("unsupported_response_type", "response_type must be code")
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or not re.fullmatch(
        r"[\w\-]{43}", challenge, re.ASCII
    ):
        raise OAuthError("invalid_request", "PKCE with S256 is required")
    _check_resource(request, params)
    return {
        "client_id": client_id,
        "client_name": name,
        "redirect_uri": redirect_uri,
        "code_challenge": challenge,
        "state": params.get("state"),
    }


def _redirect(url):
    # not HttpResponseRedirect: it refuses the schemes of desktop clients
    return HttpResponse(status=302, headers={"Location": iri_to_uri(url)})


def _redirect_to_client(request, authorization, **params):
    if authorization["state"] is not None:
        params["state"] = authorization["state"]
    params["iss"] = resource_url(request)
    uri = authorization["redirect_uri"]
    return _redirect(f"{uri}{'&' if '?' in uri else '?'}{urlencode(params)}")


def _sso_enabled():
    # the core only starts an SSO login with exactly one enabled configuration
    return SSOStartView().current_auth_config is not None


def _page(request, step, status=200, **context):
    context |= {"step": step, "logo": LOGO}
    response = render(request, "mcp/authorize.html", context, status=status)
    # No form-action: browsers also apply it to the redirects to the client and
    # to the SSO server
    response["Content-Security-Policy"] = (
        "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    )
    response["X-Frame-Options"] = "DENY"
    return response


@csrf_exempt  # replaced by the middleware below
@decorator_from_middleware(PublicOriginCsrfMiddleware)
@require_http_methods(["GET", "POST"])
@never_cache
def authorize(request):
    try:
        authorization = _authorization_request(request)
    except OAuthError as error:
        return _page(request, "error", status=400, error=str(error))

    action = request.POST.get("action")
    here = f"?{request.META['QUERY_STRING']}"

    if action == "switch":
        logout(request)
        return _redirect(here)
    if action == "sso" and _sso_enabled():
        response = SSOStartView().get(request)
        # after the call, which drops any pending authorization
        request.session[SSO_SESSION_KEY] = {
            "url": f"{resource_url(request)}/authorize{here}",
            "expires": time.time() + SSO_LIFETIME,
        }
        return response

    error = None
    if action == "login":
        user = authenticate(
            request,
            username=request.POST.get("username"),
            password=request.POST.get("password"),
        )
        if user is not None:
            login(request, user)
            return _redirect(here)
        error = "Wrong username or password."

    if error or not request.user.is_authenticated:
        if not error and "sso_error" in request.GET:
            error = "The SSO sign-in failed."
        return _page(
            request,
            "login",
            client_name=authorization["client_name"],
            sso=_sso_enabled(),
            error=error,
        )
    if not request.user.has_perms(CONNECT_PERMISSIONS):
        return _page(request, "denied", status=403)
    if action == "deny":
        return _redirect_to_client(request, authorization, error="access_denied")
    if action == "approve":
        now = timezone.now()
        AuthorizationCode.objects.filter(expires_at__lt=now).delete()
        code = secrets.token_urlsafe(32)
        AuthorizationCode.objects.create(
            code_hash=_digest(code),
            client_hash=_digest(authorization["client_id"]),
            user=request.user,
            redirect_uri=authorization["redirect_uri"],
            code_challenge=authorization["code_challenge"],
            expires_at=now + CODE_LIFETIME,
        )
        return _redirect_to_client(request, authorization, code=code)

    redirect = urlsplit(authorization["redirect_uri"])
    return _page(
        request,
        "consent",
        client_name=authorization["client_name"],
        redirect_host=(
            redirect.netloc
            if redirect.scheme in ("http", "https")
            else f"{redirect.scheme}://{redirect.netloc}"
        ),
        is_local=_is_loopback(redirect),
    )


# --- Token -------------------------------------------------------------------


def _exchange(request):
    params = request.POST
    if params.get("grant_type") != "authorization_code":
        raise OAuthError(
            "unsupported_grant_type", "grant_type must be authorization_code"
        )
    _check_resource(request, params)

    codes = AuthorizationCode.objects.filter(code_hash=_digest(params.get("code", "")))
    row = codes.select_related("user").first()
    # The DELETE decides: of two concurrent exchanges, only one removes the row
    if row is None or not codes.delete()[0]:
        raise OAuthError("invalid_grant", "Unknown or already used code")

    verifier = sha256(params.get("code_verifier", "").encode()).digest()
    challenge = urlsafe_b64encode(verifier).rstrip(b"=").decode()
    if (
        row.expires_at < timezone.now()
        or row.redirect_uri != params.get("redirect_uri")
        or not constant_time_compare(
            row.client_hash, _digest(params.get("client_id", ""))
        )
        or not constant_time_compare(row.code_challenge, challenge)
    ):
        raise OAuthError("invalid_grant", "The code does not match this request")
    if not row.user.is_active or not row.user.has_perms(CONNECT_PERMISSIONS):
        raise OAuthError("invalid_grant", "The user may not connect a client")
    return row.user


@csrf_exempt
@require_POST
@never_cache
def token(request):
    try:
        user = _exchange(request)
    except OAuthError as error:
        return _error(error)
    instance, access_token = AuthToken.objects.create(user=user)
    body = {"access_token": access_token, "token_type": "Bearer"}
    # With auto refresh the lifetime is an inactivity delay: announcing it would
    # make clients drop a token still in use
    if instance.expiry and not knox_settings.AUTO_REFRESH:
        body["expires_in"] = int((instance.expiry - timezone.now()).total_seconds())
    return JsonResponse(body)


# --- SSO return --------------------------------------------------------------


def _frontend_token(response):
    """Token the core just issued for the frontend, None when the login failed."""
    fragment = parse_qs(urlsplit(response.get("Location", "")).fragment)
    if "token_authentication" in fragment:
        return fragment["token_authentication"][0]
    # the core answers in JSON when FRONTEND_REDIRECT is not set
    if response.get("Content-Type", "").startswith("application/json"):
        return json.loads(response.content).get("token_authentication")
    return None


def wrap_sso_views():
    """
    The identity provider only knows /callback/, which always ends on the
    frontend: when an MCP authorization is pending in the session, end on the
    authorization page instead.
    """
    start, callback = SSOStartView.get, CallbackView.get

    def sso_start(self, request, *args, **kwargs):
        # a new SSO login supersedes an abandoned MCP authorization
        if SSO_SESSION_KEY in request.session:
            del request.session[SSO_SESSION_KEY]
        return start(self, request, *args, **kwargs)

    def sso_callback(self, request, *args, **kwargs):
        pending = None
        if SSO_SESSION_KEY in request.session:
            pending = request.session.pop(SSO_SESSION_KEY)
        response = callback(self, request, *args, **kwargs)
        if not pending or pending["expires"] < time.time() or not is_enabled():
            return response
        access_token = _frontend_token(response) if response else None
        if access_token is None:
            return _redirect(f"{pending['url']}&sso_error=1")
        AuthToken.objects.filter(digest=hash_token(access_token)).delete()
        return _redirect(pending["url"])

    SSOStartView.get, CallbackView.get = sso_start, sso_callback
