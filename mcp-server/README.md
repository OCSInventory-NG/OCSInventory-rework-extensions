# MCP Server Extension for OCS Inventory

OCS Inventory extension that serves a read-only
[MCP](https://modelcontextprotocol.io) endpoint from the backend itself, so
that an AI assistant can query the inventory. The client only needs the URL, for example
`https://ocs.example.com/api/mcp`: the user signs in with their usual OCS
account (local, LDAP or SSO) and the assistant sees what that account sees.

## Features

- 15 read-only tools: machine search and details, inventory schema, detailed
  inventory, search on any collected value, dashboard figures, compliance, OS
  end of life, and a generic reader limited to an allowlist of resources
- Every tool calls the existing API views with the identity of the user:
  permissions, asset scope and visibility rules apply unchanged
- Sign-in from the browser: OAuth 2.1 authorization server (PKCE, dynamic client
  registration) in front of the OCS authentication, with a consent screen
- Dedicated permissions, `view_mcp` and `add_mcp`, set in the web console
- Capped answers, always marked as truncated when they are
- One log line per tool call (user, tool, outcome), without the arguments

## Requirements

- OCS Inventory 3.1.0+ (Server Backend Rework): older backends have no asset scope
- HTTPS, required by MCP clients except on localhost
- No new external dependency (`jsonschema` ships with `drf-spectacular`, already
  a core requirement)

There is no frontend part.

## Installation

**1. Copy the extension files**

```bash
cp -r backend/mcp /path/to/ocsinventory-backend/extensions/
```

The folder must be named `mcp` once deployed: it must match the `django_app`
declared in `extension.json` and is what Django uses as the app label.

**2. Install and enable the extension**

```bash
python manage.py extensions install mcp --enable
```

**3. Restart the application server**

The routes are only mounted at startup. Disabling the extension, on the other
hand, applies at once.

**4. Check the permissions** (see below), then configure the reverse proxy if the
backend is not at the root of its host.

## Permissions

Set in the group screen of the web console, on the `mcp` line. They add to the
other permissions and widen none.

| Permission | Allows |
|---|---|
| `view_mcp` | Using the endpoint, checked on every call |
| `add_mcp` | Connecting a new AI client from the browser, with `view_mcp` |

Removing `add_mcp` does not cut the clients already connected, removing
`view_mcp` does.

Every `python manage.py migrate` resets the default groups: `super-admin` and
`admin` get both, `user` gets `view_mcp`. The members of `user` cannot connect a
client from the browser, but can use the endpoint with an OCS token obtained
otherwise. To refuse it to someone, use a custom group instead of these.

## Connecting a client

The user signs in from the browser on the first connection.

### Claude Code

```bash
claude mcp add --transport http ocs https://ocs.example.com/api/mcp
```

then `/mcp` to sign in.

### ChatGPT

```bash
codex mcp add ocs --url https://ocs.example.com/api/mcp
codex mcp login ocs
```

### opencode

```bash
opencode mcp add ocs --url https://ocs.example.com/api/mcp
opencode mcp auth ocs
```

### Without a browser

Use an existing OCS token:

```bash
curl -d username=alice -d password=... https://ocs.example.com/api/api-auth/token
export OCS_TOKEN=<token>

claude mcp add --transport http ocs https://ocs.example.com/api/mcp \
    --header "Authorization: Token $OCS_TOKEN"
codex mcp add ocs --url https://ocs.example.com/api/mcp \
    --bearer-token-env-var OCS_TOKEN
opencode mcp add ocs --url https://ocs.example.com/api/mcp \
    --header 'Authorization=Bearer {env:OCS_TOKEN}'
```

In other clients, add a remote (HTTP) MCP server with the same URL.

### Tokens

The client receives a **standard OCS token**, with all the rights of the user on
the whole API, not only on this endpoint. The consent screen says so.

- It expires after `TOKEN_TTL` hours without use (10 by default). There is no refresh token: the client opens the sign-in page again.
- Signing out of the web console (`/logout/`) revokes all the tokens of the user, those of MCP clients included.

## Reverse proxy

MCP clients compare the URLs announced by the server with the one they were given, and look for the discovery documents at the root of the host:

| Document | URL for `https://ocs.example.com/api/mcp` |
|---|---|
| Protected resource | `/.well-known/oauth-protected-resource/api/mcp` |
| Authorization server | `/.well-known/oauth-authorization-server/api/mcp` |

When the web console shares the host, its `try_files ... /index.html` answers
these with an HTML page and the connection fails. Add before it (nginx):

```nginx
# The API, with its prefix stripped
location /api/ {
    proxy_pass http://ocs-backend/;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Prefix /api;
}

# MCP discovery documents, always at the root of the host
location ~ ^/\.well-known/oauth-(protected-resource|authorization-server)(/api/mcp)?$ {
    proxy_pass http://ocs-backend;
    proxy_set_header Host $http_host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Prefix /api;
}

# Clients probe these too: a real 404 instead of the page of the web console
location ~ ^/\.well-known/openid-configuration {
    return 404;
}
```

The public URL is read from the `X-Forwarded-*` headers above. If the proxy
cannot send them, set it in `config.json`: `"public_url":
"https://ocs.example.com/api"` (the URL of the backend, without `/mcp`).

## SSO

The sign-in page offers "Sign in with SSO" when an OIDC or CAS configuration is
enabled. It uses the same `/callback/` URL as the web console: nothing to change
on the identity provider, but SSO must already work with the web console, on the
same host as the MCP endpoint. Usual SSO sign-ins are not affected.

## Configuration

`config.json`, read at startup:

| Key | Default | Description |
|---|---|---|
| `public_url` | `""` | Public URL of the backend, guessed from the request when empty |
| `default_limit` | `50` | Rows returned when the client asks for no limit |
| `max_limit` | `200` | Highest limit accepted |
| `max_sections` | `200` | Inventory rows returned for one machine |
| `max_response_chars` | `100000` | Above this size an answer is replaced by an error |

## Tools

| Tool | Purpose |
|---|---|
| `ping` | Connection check, name of the signed-in user |
| `search_assets`, `get_asset` | Machines by name, OS, IP, serial, domain |
| `list_templates`, `describe_inventory_schema` | What the inventory collects |
| `get_asset_inventory` | Detailed inventory of a machine |
| `search_inventory` | Machines by any collected value (software, BIOS...) |
| `get_dashboard_stats` | Dashboard figures |
| `list_compliance_rules`, `get_compliance_results`, `get_asset_compliance`, `compliance_summary` | Compliance |
| `get_eol_status` | OS end of life |
| `ocs_list_resources`, `ocs_query` | Other resources of the allowlist |

## Limitations

- Read-only. Configuration, users, authentication, deployment, automation and
  SNMP credentials are never exposed, nor vulnerabilities in this version.
- `notes` and `accountinfo/data` are refused to users restricted to some
  machines, because the API does not apply that restriction to them.
- `asset/groups` lists the ids of all the machines of a group, as the API does.
- `search_inventory` searches 20 fields at most: give a section for common names.
  The core search has no sort order, pages may overlap if data changes.
- Inventory values come from the machines and may hold text written to mislead the
  assistant. It is told to treat them as data and has no way to write in OCS
  through this extension, but its other tools are out of the control of OCS.
- Desktop clients redirecting to their own scheme are accepted for reverse domain
  names (`com.example.app:`) and for the list `APP_SCHEMES` in `oauth.py`.
- Client ID Metadata Documents are not supported, clients register dynamically.

## Logs

Logger `extensions.mcp`, in `logs/ocs_backend.log`:

```
user='alice' tool=search_assets outcome=success
```

`outcome` is `success`, `denied` or `error`.

## Tests

From the backend, once the extension is installed:

```bash
python -m pytest extensions/mcp
```

## Structure

```
backend/
└── mcp/
    ├── apps.py            # Django config, SSO return hook
    ├── conf.py            # config.json and public URL
    ├── models.py          # Pending authorizations, permissions
    ├── oauth.py           # Discovery, registration, sign-in, consent, token
    ├── tools.py           # The tools and their access to the API views
    ├── views.py           # MCP endpoint (JSON-RPC over HTTP)
    ├── urls.py
    ├── logo.png           # Illustration of the console sign-in page
    ├── templates/mcp/authorize.html
    ├── tests.py
    ├── extension.json
    ├── config.json
    └── migrations/
```
