import importlib
import json
import logging
import re
import sys
import time
from base64 import urlsafe_b64encode
from hashlib import sha256
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from asset.inventory_field.models import InventoryField
from asset.inventory_section.models import InventorySection
from auth.auth_config.models import AuthConfig
from auth.auth_method.models import AuthMethod
from compliance.models import AssetEOLStatus, ComplianceResult, ComplianceRule
from django.contrib.auth.models import Group, Permission, User
from django.core.management import call_command
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import clear_url_caches
from django.utils import timezone
from extension.models import Extension
from inventory.field.models import Field
from inventory.section.models import Section
from inventory.template.models import Template
from knox.models import AuthToken
from search.models import Search

from extensions.mcp import conf, tools
from extensions.mcp.models import AuthorizationCode
from extensions.mcp.oauth import is_acceptable_redirect_uri

PUBLIC = "https://ocs.test"
RESOURCE = f"{PUBLIC}/mcp"
REDIRECT = "http://127.0.0.1:5000/callback"
VERIFIER = "v" * 50
CHALLENGE = urlsafe_b64encode(sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


def rebuild_urls():
    clear_url_caches()
    sys.modules.pop("extensions.mcp.urls", None)
    sys.modules.pop("ocsinventory_backend.urls", None)
    importlib.import_module("ocsinventory_backend.urls")


@pytest.fixture(autouse=True)
def _mount_extension_urls(db):
    """The core builds its URLconf at import time, from the enabled extensions."""
    Extension.objects.update_or_create(
        django_app="mcp", defaults={"name": "MCP Server", "enabled": True}
    )
    rebuild_urls()
    yield
    clear_url_caches()
    sys.modules.pop("ocsinventory_backend.urls", None)


@pytest.fixture
def local_auth(db):
    AuthMethod.objects.update_or_create(
        name="LOCAL", defaults={"auth_type": "OTHER", "priority": 0, "enabled": True}
    )


@pytest.fixture
def make_user(db):
    def _make(*codenames, username="alice", superuser=False):
        user = User.objects.create_user(username, password="s3cret-pwd")
        user.is_superuser = superuser
        user.save()
        user.user_permissions.set(
            Permission.objects.filter(codename__in=("view_mcp", "add_mcp", *codenames))
        )
        return user

    return _make


def rpc(token, method, params=None, scheme="Bearer", path="/mcp", **headers):
    if token:
        headers["Authorization"] = f"{scheme} {token}"
    return Client().post(
        path,
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}),
        content_type="application/json",
        headers=headers,
    )


def call(user, name, /, **arguments):
    """Runs a tool through the HTTP endpoint: (is_error, text or decoded result)."""
    _, token = AuthToken.objects.create(user=user)
    response = rpc(token, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    text = result["content"][0]["text"]
    return result["isError"], text if result["isError"] else json.loads(text)


def ok(user, name, /, **arguments):
    error, data = call(user, name, **arguments)
    assert not error, data
    return data


def refused(user, name, /, **arguments):
    error, text = call(user, name, **arguments)
    assert error, text
    return text


@pytest.fixture
def schema(db):
    """Template with SOFTWARES(NAME, VERSION) and DISKS(SIZE, SIZE)."""
    template = Template.objects.create(name="Test", os="VIRT")
    softwares = Section.objects.create(name="TEST SOFTWARES", template=template)
    disks = Section.objects.create(name="TEST DISKS", template=template)
    return {
        "softwares": softwares,
        "disks": disks,
        "name": Field.objects.create(name="TESTNAME", section=softwares, order=1),
        "version": Field.objects.create(name="TESTVER", section=softwares, order=2),
        "size1": Field.objects.create(name="SIZE", section=disks, order=1),
        "size2": Field.objects.create(name="SIZE", section=disks, order=2),
    }


def add_row(asset, section, values):
    row = InventorySection.objects.create(base=asset, template_section=section)
    for field, value in values.items():
        InventoryField.objects.create(
            inventory_section=row, template_field=field, value=value
        )


# --- Transport ---------------------------------------------------------------


class TestTransport:
    @pytest.fixture
    def token(self, make_user):
        return AuthToken.objects.create(user=make_user())[1]

    @pytest.mark.parametrize("path", ["/mcp", "/mcp/"])
    def test_initialize_with_and_without_slash(self, token, path):
        body = rpc(token, "initialize", {"protocolVersion": "2025-06-18"}, path=path)
        result = body.json()["result"]
        assert result["protocolVersion"] == "2025-06-18"
        assert "untrusted" in result["instructions"]

    def test_unknown_version_gets_ours(self, token):
        result = rpc(token, "initialize", {"protocolVersion": "1999-01-01"}).json()
        assert result["result"]["protocolVersion"] == "2025-11-25"

    def test_notification_is_accepted_without_body(self, token):
        response = Client().post(
            "/mcp",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert (response.status_code, response.content) == (202, b"")

    def test_get_is_not_allowed(self, token):
        response = Client().get("/mcp", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 405

    @pytest.mark.parametrize(
        "body, code", [("{", -32700), ("[]", -32600), ('"x"', -32600), ("{}", -32600)]
    )
    def test_malformed_bodies(self, token, body, code):
        response = Client().post(
            "/mcp",
            body,
            content_type="application/json",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 400
        assert response.json()["error"]["code"] == code

    def test_unknown_method_and_tool(self, token):
        assert rpc(token, "x").json()["error"]["code"] == -32601
        response = rpc(token, "tools/call", {"name": "delete_asset"})
        assert response.json()["error"]["code"] == -32602

    def test_foreign_origin_is_refused(self, token):
        assert rpc(token, "ping", Origin="https://evil.test").status_code == 403
        assert rpc(token, "ping", Origin="null").status_code == 403
        assert rpc(token, "ping", Origin="http://testserver").status_code == 200
        assert rpc(token, "ping", Origin="http://localhost:6274").status_code == 200

    def modern(self, token, method, version="2026-07-28", params=None, **headers):
        meta = {
            "io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
        headers = {
            "MCP-Protocol-Version": version,
            "Mcp-Method": method,
            **headers,
        }
        return rpc(token, method, {"_meta": meta, **(params or {})}, **headers)

    def test_current_protocol(self, token):
        result = self.modern(token, "server/discover").json()["result"]
        assert result["supportedVersions"] == ["2026-07-28"]
        assert result["resultType"] == "complete"
        assert self.modern(token, "tools/list").json()["result"]["ttlMs"]
        result = self.modern(
            token, "tools/call", params={"name": "ping"}, **{"Mcp-Name": "ping"}
        ).json()["result"]
        assert result["isError"] is False

    def test_current_protocol_errors(self, token):
        response = self.modern(token, "tools/list", version="2099-01-01")
        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == -32022 and "2026-07-28" in error["data"]["supported"]
        response = self.modern(token, "tools/list", **{"Mcp-Method": "tools/call"})
        assert response.json()["error"]["code"] == -32020
        assert self.modern(token, "ping").status_code == 404

    def test_tool_list(self, token):
        listed = rpc(token, "tools/list").json()["result"]["tools"]
        assert {tool["name"] for tool in listed} == {
            "ping", "search_assets", "get_asset", "list_templates",
            "describe_inventory_schema", "get_asset_inventory", "search_inventory",
            "get_dashboard_stats", "list_compliance_rules", "get_compliance_results",
            "get_asset_compliance", "get_eol_status", "compliance_summary",
            "ocs_list_resources", "ocs_query",
        }  # fmt: skip
        for tool in listed:
            assert tool["annotations"]["readOnlyHint"] is True
            assert tool["inputSchema"]["additionalProperties"] is False
            tools.Draft202012Validator.check_schema(tool["inputSchema"])


# --- Authentication and permission -------------------------------------------


class TestAccess:
    def test_anonymous_is_sent_to_the_metadata(self):
        response = rpc(None, "ping")
        assert response.status_code == 401
        assert response["WWW-Authenticate"] == (
            'Bearer resource_metadata="http://testserver/.well-known/'
            'oauth-protected-resource/mcp"'
        )

    @pytest.mark.parametrize("scheme", ["Bearer", "Token", "bearer"])
    def test_both_schemes(self, make_user, scheme):
        _, token = AuthToken.objects.create(user=make_user())
        assert rpc(token, "ping", scheme=scheme).status_code == 200

    def test_bearer_stays_refused_elsewhere(self, make_user):
        _, token = AuthToken.objects.create(user=make_user("view_inventorybase"))
        headers = {"Authorization": f"Bearer {token}"}
        assert Client().get("/asset/bases/", headers=headers).status_code == 401

    def test_bad_revoked_and_expired_tokens(self, make_user):
        user = make_user()
        instance, token = AuthToken.objects.create(user=user)
        assert rpc("nope", "ping").status_code == 401
        assert rpc("\u00e9t\u00e9", "ping").status_code == 401
        instance.expiry = timezone.now()
        instance.save()
        assert rpc(token, "ping").status_code == 401
        instance, token = AuthToken.objects.create(user=user)
        instance.delete()
        assert rpc(token, "ping").status_code == 401

    def test_permission_is_checked_on_every_call(self, make_user):
        user = make_user()
        _, token = AuthToken.objects.create(user=user)
        assert rpc(token, "tools/list").status_code == 200
        user.user_permissions.clear()
        assert rpc(token, "tools/list").status_code == 403
        group = Group.objects.create(name="AI")
        group.permissions.add(Permission.objects.get(codename="view_mcp"))
        user.groups.add(group)
        assert rpc(token, "tools/list").status_code == 200

    def test_permissions_of_the_default_groups(self, make_user, api_client):
        call_command("migrate", verbosity=0)

        def granted(codename):
            groups = Group.objects.filter(permissions__codename=codename)
            return set(groups.values_list("name", flat=True))

        assert granted("view_mcp") == {"super-admin", "admin", "user"}
        assert granted("add_mcp") == {"super-admin", "admin"}
        names = [p["codename"] for p in api_client.get("/permissions/").json()]
        assert {"view_mcp", "add_mcp"} <= set(names)
        assert not [n for n in names if n.endswith("_authorizationcode")]

    def test_ping_names_the_user(self, make_user):
        assert ok(make_user(), "ping")["username"] == "alice"

    def test_each_resource_needs_its_own_permission(self, make_user, make_asset):
        make_asset("pc")
        user = make_user("view_inventorybase")
        assert ok(user, "search_assets")["total"] == 1
        assert "Permission denied" in refused(user, "list_compliance_rules")
        assert "Permission denied" in refused(user, "ocs_query", resource="notes")

    def test_disabling_applies_at_once_then_unmounts(self, make_user):
        _, token = AuthToken.objects.create(user=make_user())
        Extension.objects.filter(django_app="mcp").update(enabled=False)
        well_known = "/.well-known/oauth-protected-resource/mcp"
        for _ in range(2):
            assert rpc(token, "ping").status_code == 404
            assert Client().get(well_known).status_code == 404
            assert Client().get("/mcp/authorize").status_code == 404
            assert Client().get("/api-check/").status_code == 200
            rebuild_urls()

    def test_calls_are_logged_without_values(self, make_user, caplog):
        user = make_user("view_inventorybase")
        with caplog.at_level(logging.INFO, logger="extensions.mcp"):
            call(user, "search_assets", name="confidential")
            call(user, "list_compliance_rules")
            call(user, "search_assets", limit=0)
        lines = [r.getMessage() for r in caplog.records if r.name == "extensions.mcp"]
        assert lines == [
            "user='alice' tool=search_assets outcome=success",
            "user='alice' tool=list_compliance_rules outcome=denied",
            "user='alice' tool=search_assets outcome=error",
        ]


# --- Scope and read-only -----------------------------------------------------


class TestScope:
    @pytest.fixture
    def user(self, scope_setup, make_scoped_user, schema):
        for asset in (scope_setup.visible, scope_setup.hidden):
            add_row(asset, schema["softwares"], {schema["name"]: "firefox"})
        return make_scoped_user(
            "view_mcp", "view_inventorybase", "view_template", "view_inventorysection",
            "view_note", "view_accountinfodata",
            asset_groups=[scope_setup.paris],
        )  # fmt: skip

    def test_only_visible_machines(self, user, scope_setup):
        found = ok(user, "search_assets")["results"]
        assert [a["id"] for a in found] == [scope_setup.visible.id]
        found = ok(user, "search_inventory", field="TESTNAME", value="firefox")
        assert found["total"] == 1
        assert found["results"][0]["id"] == scope_setup.visible.id
        assert ok(user, "ping")["restricted_to_asset_scope"] is True

    def test_hidden_machine_looks_like_a_missing_one(self, user, scope_setup):
        for tool in ("get_asset", "get_asset_inventory"):
            hidden = refused(user, tool, asset_id=scope_setup.hidden.id)
            assert hidden == refused(user, tool, asset_id=999999)

    def test_unscoped_resources_are_refused(self, user):
        for resource in ("notes", "accountinfo/data"):
            assert "restricted" in refused(user, "ocs_query", resource=resource)


class TestReadOnly:
    ARGUMENTS = {
        "get_asset": {"include_inventory": True},
        "search_inventory": {"field": "TESTNAME", "value": "x", "exact": False},
        "get_dashboard_stats": {"metric": "total_ALL"},
        "ocs_query": {"resource": "asset/bases"},
    }

    def test_no_tool_writes(self, make_user, make_asset, schema):
        asset = make_asset("pc")
        user = make_user(superuser=True)
        for name, entry in tools.TOOLS.items():
            arguments = dict(self.ARGUMENTS.get(name, {}))
            if "asset_id" in entry["definition"]["inputSchema"]["required"]:
                arguments["asset_id"] = asset.id
            with CaptureQueriesContext(connection) as queries:
                result = tools.call_tool(user, name, arguments)
            assert not result["isError"], (name, result)
            assert all(
                q["sql"].startswith(("SELECT", "SAVEPOINT", "RELEASE")) for q in queries
            ), name

    def test_every_resource_and_metric_can_be_read(self, make_user):
        user = make_user(superuser=True)
        for resource, expand in tools.READ_RESOURCES.items():
            data = ok(user, "ocs_query", resource=resource, limit=1, expand=expand)
            assert data["returned"] <= 1
        for metric in tools.METRICS:
            ok(user, "get_dashboard_stats", metric=metric)

    @pytest.mark.parametrize(
        "resource", ["auth_config", "users", "config", "asset/bases/../../users", ""]
    )
    def test_fetch_refuses_anything_else(self, make_user, resource):
        with pytest.raises(tools.ToolError):
            tools.fetch(make_user(superuser=True), resource)

    def test_fetch_only_emits_get_or_search(self, make_user):
        user, sent = make_user(superuser=True), []

        def spy(path):
            match = resolve(path)
            view = match.func

            def record(request, *args, **kwargs):
                sent.append((request.method, request.path))
                return view(request, *args, **kwargs)

            match.func = record
            return match

        resolve = tools.resolve
        with patch.object(tools, "resolve", spy):
            tools.fetch(user, "asset/bases", params={"limit": 1, "_method": "DELETE"})
            tools.fetch(user, "users", search=[], params={"limit": 1, "delete": 1})
        assert sent == [("GET", "/asset/bases/"), ("POST", "/search/")]


# --- Defects of the prototype ------------------------------------------------


class TestQuery:
    @pytest.fixture
    def user(self, make_user):
        return make_user(superuser=True)

    def test_id_cannot_escape_the_allowlist(self, user):
        for bad in ("../../auth_config", "1/../../users", "enabled", "1", 0):
            assert "Invalid" in refused(
                user, "ocs_query", resource="extensions", id=bad
            )
        assert "Invalid" in refused(user, "ocs_query", resource="config")

    def test_unknown_filter_is_refused(self, user, make_asset):
        make_asset("pc")
        for bad in ("nome", "accountinfo", "limit", "expand", "name__icontains"):
            message = refused(
                user, "ocs_query", resource="asset/bases", filters={bad: "true"}
            )
            assert "Unknown filter" in message and "osname" in message
        found = ok(user, "ocs_query", resource="asset/bases", filters={"name": "zz"})
        assert found["total"] == 0

    def test_ignored_values_are_refused(self, user):
        assert "true or false" in refused(
            user, "ocs_query", resource="compliance/rules", filters={"enabled": "maybe"}
        )
        assert "Cannot order" in refused(
            user, "ocs_query", resource="asset/bases", ordering="-nope"
        )
        ok(user, "ocs_query", resource="asset/bases", ordering="-name")
        ok(user, "ocs_query", resource="compliance/rules", filters={"enabled": False})

    def test_bad_filter_value_explains_the_400(self, user):
        message = refused(
            user, "ocs_query", resource="asset/logs", filters={"asset": 999}
        )
        assert "asset" in message and "valid choice" in message

    def test_expand_cannot_leak_users(self, user):
        Search.objects.create(name="s", user=user, visibility="public", search=[])
        for bad in ("user", "*", "groups"):
            assert "Cannot expand" in refused(
                user, "ocs_query", resource="search/save", expand=[bad]
            )
        item = ok(user, "ocs_query", resource="search/save")["results"][0]
        assert item["user"] == user.id


class TestLimits:
    def test_every_page_is_bounded(self, make_user, make_asset):
        user = make_user(superuser=True)
        for index in range(3):
            make_asset(f"pc{index}")
        for bad in (0, -1, tools.MAX_LIMIT + 1, "10", True):
            assert "Invalid" in refused(user, "search_assets", limit=bad)
        assert "Invalid" in refused(user, "search_assets", offset=-1)
        page = ok(user, "search_assets", limit=2)
        assert (page["total"], page["returned"], page["truncated"]) == (3, 2, True)
        page = ok(user, "search_assets", limit=2, offset=2)
        assert (page["returned"], page["truncated"]) == (1, False)
        with patch.object(tools, "fetch", wraps=tools.fetch) as fetch:
            tools.call_tool(user, "ocs_query", {"resource": "asset/bases"})
        assert fetch.call_args.kwargs["params"]["limit"] == tools.DEFAULT_LIMIT

    def test_oversized_answer_is_an_error(self, make_user):
        with patch.object(tools, "MAX_RESPONSE_CHARS", 100):
            assert "too large" in refused(
                make_user(superuser=True), "ocs_query", resource="fields"
            )


class TestInventory:
    @pytest.fixture
    def user(self, make_user):
        return make_user(superuser=True)

    @pytest.fixture
    def asset(self, make_asset, schema):
        asset = make_asset("pc")
        for index in range(5):
            add_row(
                asset,
                schema["softwares"],
                {schema["name"]: f"soft {index}", schema["version"]: "1"},
            )
        add_row(asset, schema["disks"], {schema["size1"]: "10", schema["size2"]: "20"})
        return asset

    def test_repeated_fields_are_stacked(self, user, asset):
        data = ok(user, "get_asset_inventory", asset_id=asset.id)
        assert data["inventory"]["TEST DISKS"] == [{"SIZE": ["10", "20"]}]
        assert len(data["inventory"]["TEST SOFTWARES"]) == 5
        assert (data["total_rows"], data["truncated"]) == (6, False)

    def test_section_past_the_cap_is_found(self, user, asset):
        data = ok(user, "get_asset_inventory", asset_id=asset.id, max_sections=2)
        assert (data["total_rows"], data["truncated"]) == (6, True)
        assert "TEST DISKS" not in data["inventory"]
        data = ok(
            user,
            "get_asset_inventory",
            asset_id=asset.id,
            max_sections=2,
            section="test disks",
        )
        assert data["inventory"] == {"TEST DISKS": [{"SIZE": ["10", "20"]}]}
        assert data["truncated"] is False

    def test_offset_walks_through_several_sections(self, user, asset):
        seen = []
        for offset in (0, 2, 4):
            page = ok(
                user,
                "get_asset_inventory",
                asset_id=asset.id,
                section="TEST ",
                max_sections=2,
                offset=offset,
            )
            assert page["total_rows"] == 6
            assert page["truncated"] is (offset < 4)
            seen += [
                row.get("TESTNAME", "disk")
                for rows in page["inventory"].values()
                for row in rows
            ]
        assert seen == [f"soft {index}" for index in range(5)] + ["disk"]

    def test_unknown_section(self, user, asset):
        assert "describe_inventory_schema" in refused(
            user, "get_asset_inventory", asset_id=asset.id, section="nope"
        )
        assert "Invalid" in refused(
            user, "get_asset_inventory", asset_id=asset.id, max_sections=-1
        )

    def test_describe_schema(self, user, schema):
        data = ok(user, "describe_inventory_schema", section="test softwares")
        assert data["sections"] == {
            "TEST SOFTWARES": {"os": ["VIRT"], "fields": ["TESTNAME", "TESTVER"]}
        }


class TestSearchInventory:
    @pytest.fixture
    def user(self, make_user, make_asset, schema):
        for index in range(3):
            asset = make_asset(f"pc{index}")
            add_row(asset, schema["softwares"], {schema["name"]: "Firefox ESR"})
            add_row(asset, schema["softwares"], {schema["name"]: "firefox"})
        return make_user(superuser=True)

    def test_exact_and_contains(self, user):
        data = ok(user, "search_inventory", field="testname", value="FIREFOX")
        assert data["total"] == 3
        first = data["results"][0]
        assert first["match"] == {"section": "TEST SOFTWARES", "TESTNAME": "firefox"}
        assert first["other_matches"] == 0
        data = ok(user, "search_inventory", field="TESTNAME", value="fox", exact=False)
        assert data["total"] == 3
        assert data["results"][0]["other_matches"] == 1
        assert ok(user, "search_inventory", field="TESTNAME", value="fox")["total"] == 0

    def test_total_comes_from_the_server(self, user):
        data = ok(user, "search_inventory", field="TESTNAME", value="firefox", limit=2)
        assert (data["total"], data["returned"], data["truncated"]) == (3, 2, True)

    def test_section_and_candidates(self, user):
        data = ok(
            user,
            "search_inventory",
            field="TESTNAME",
            value="firefox",
            section="TEST SOFTWARES",
        )
        assert data["searched_fields"] == [
            {"section": "TEST SOFTWARES", "field": "TESTNAME", "os": "VIRT"}
        ]
        assert "No such field" in refused(
            user,
            "search_inventory",
            field="TESTNAME",
            value="firefox",
            section="TEST DISKS",
        )

    def test_too_many_candidates_ask_for_a_section(self, user):
        message = refused(user, "search_inventory", field="NAME", value="x")
        assert "give a section among" in message and "SOFTWARES" in message

    @pytest.mark.parametrize("bad", ["", "   "])
    def test_empty_criteria_are_refused(self, user, bad):
        assert "Invalid" in refused(
            user, "search_inventory", field="TESTNAME", value=bad
        )
        assert "Invalid" in refused(user, "search_inventory", field=bad, value="x")

    def test_server_error_is_clean(self, user):
        for target in ("process_search", "paginate_queryset"):
            with patch(
                f"search.views.SearchView.{target}", side_effect=KeyError("s3cret")
            ):
                message = refused(
                    user, "search_inventory", field="TESTNAME", value="firefox"
                )
            assert "server" in message.lower() and "s3cret" not in message


class TestCompliance:
    @pytest.fixture
    def assets(self, make_asset):
        assets = [make_asset(f"pc{index}") for index in range(3)]
        rule = ComplianceRule.objects.create(
            name="TLS", type="Security", severity="high", logic={}
        )
        for asset, status in zip(assets, ("compliant", "non_compliant", "unknown")):
            ComplianceResult.objects.create(asset=asset, rule=rule, status=status)
        AssetEOLStatus.objects.create(asset=assets[0], product="ubuntu", is_eol=True)
        AssetEOLStatus.objects.create(asset=assets[1], product="ubuntu", is_eol=False)
        AssetEOLStatus.objects.create(asset=assets[2], product=None, is_eol=False)
        return assets

    def test_unknown_results_are_kept(self, make_user, assets):
        user = make_user(superuser=True)
        data = ok(user, "get_asset_compliance", asset_id=assets[2].id)
        assert data["counts"] == {"compliant": 0, "non_compliant": 0, "unknown": 1}
        assert data["checks"]["results"][0]["rule"] == "TLS"
        assert data["eol"]["status"] == "unknown"
        data = ok(user, "get_compliance_results", status="unknown")
        assert [r["asset_id"] for r in data["results"]] == [assets[2].id]

    def test_unknown_product_is_not_supported(self, make_user, assets):
        user = make_user(superuser=True)
        for index, status in enumerate(("eol", "not_eol", "unknown")):
            data = ok(user, "get_eol_status", status=status)
            assert [r["asset"] for r in data["results"]] == [assets[index].id]
            assert data["results"][0]["status"] == status

    def test_summary(self, make_user, assets):
        data = ok(make_user(superuser=True), "compliance_summary")
        assert data["results"] == {"compliant": 1, "non_compliant": 1, "unknown": 1}
        assert data["rules"]["results"][0]["rule_name"] == "TLS"
        assert data["machines_by_eol_status"] == {"eol": 1, "not_eol": 1, "unknown": 1}

    def test_summary_checks_the_three_permissions(self, make_user, assets):
        user = make_user("view_complianceresult", "view_compliancerule")
        assert "view_asseteolstatus" in refused(user, "compliance_summary")


# --- OAuth -------------------------------------------------------------------


@pytest.fixture
def browser():
    """Behind a TLS proxy: Django itself is reached over plain http."""
    return Client(
        enforce_csrf_checks=True,
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "ocs.test"},
    )


def register(client, uris=(REDIRECT,), name="Claude <b>"):
    return client.post(
        "/mcp/register",
        json.dumps({"client_name": name, "redirect_uris": list(uris)}),
        content_type="application/json",
    )


@pytest.fixture
def client_id(browser):
    return register(browser).json()["client_id"]


def authorize_url(client_id, /, **overrides):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE,
        "code_challenge_method": "S256",
        "state": "st&te",
        "resource": RESOURCE,
        **overrides,
    }
    query = urlencode({k: v for k, v in params.items() if v is not None})
    return f"/mcp/authorize?{query}"


def submit(client, url, origin=PUBLIC, **data):
    page = client.get(url).content.decode()
    csrf = re.search(r'name="csrfmiddlewaretoken" value="(\w+)"', page)[1]
    return client.post(
        url, {"csrfmiddlewaretoken": csrf, **data}, headers={"Origin": origin}
    )


def sign_in(client, url, username="alice"):
    return submit(client, url, action="login", username=username, password="s3cret-pwd")


def exchange(client, client_id, code, /, **overrides):
    data = {
        "grant_type": "authorization_code",
        "client_id": client_id,
        "code": code,
        "redirect_uri": REDIRECT,
        "code_verifier": VERIFIER,
        "resource": RESOURCE,
        **overrides,
    }
    return client.post("/mcp/token", data)


def get_code(client, client_id, **overrides):
    url = authorize_url(client_id, **overrides)
    location = submit(client, url, action="approve")["Location"]
    return parse_qs(urlsplit(location).query)["code"][0]


@pytest.mark.usefixtures("local_auth")
class TestOAuth:
    def test_discovery_behind_a_prefix(self):
        headers = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "ocs.test",
            "X-Forwarded-Prefix": "/api",
        }
        client = Client(headers=headers)
        challenge = client.post("/mcp")["WWW-Authenticate"]
        url = "https://ocs.test/.well-known/oauth-protected-resource/api/mcp"
        assert challenge == f'Bearer resource_metadata="{url}"'
        resource = client.get(urlsplit(url).path).json()
        assert resource["resource"] == "https://ocs.test/api/mcp"
        issuer = resource["authorization_servers"][0]
        server = client.get("/.well-known/oauth-authorization-server/api/mcp").json()
        assert server["issuer"] == issuer
        assert server["token_endpoint"] == "https://ocs.test/api/mcp/token"
        assert server["code_challenge_methods_supported"] == ["S256"]
        other = "/.well-known/oauth-authorization-server/other"
        assert client.get(other).status_code == 404

    def test_configured_public_url_wins(self, browser):
        with patch.dict(conf.CONFIG, public_url="https://inv.example/api/"):
            data = browser.get("/.well-known/oauth-protected-resource/api/mcp").json()
        assert data["resource"] == "https://inv.example/api/mcp"

    def test_malformed_forwarded_headers_are_ignored(self):
        client = Client(
            headers={
                "X-Forwarded-Host": 'evil"x',
                "X-Forwarded-Proto": "javascript",
                "X-Forwarded-Prefix": '/a"b',
            }
        )
        data = client.get("/.well-known/oauth-protected-resource").json()
        assert data["resource"] == "http://testserver/mcp"

    def test_full_flow_with_a_local_account(self, browser, client_id, make_user):
        user = make_user()
        url = authorize_url(client_id)
        page = browser.get(url).content.decode()
        assert 'name="password"' in page and "Sign in with SSO" not in page

        assert sign_in(browser, url)["Location"] == f"?{urlsplit(url).query}"
        page = browser.get(url)
        assert page["X-Frame-Options"] == "DENY"
        assert "frame-ancestors 'none'" in page["Content-Security-Policy"]
        content = page.content.decode()
        assert "Claude &lt;b&gt;" in content and "127.0.0.1:5000" in content
        assert "alice" in content and "full rights of your account" in content

        response = submit(browser, url, action="approve")
        assert response["Location"].startswith(f"{REDIRECT}?")
        query = parse_qs(urlsplit(response["Location"]).query)
        assert query["state"] == ["st&te"] and query["iss"] == [RESOURCE]
        code = query["code"][0]
        assert not AuthorizationCode.objects.filter(code_hash=code).exists()

        response = exchange(browser, client_id, code)
        assert response.status_code == 200, response.content
        assert "no-store" in response["Cache-Control"]
        body = response.json()
        assert body["token_type"] == "Bearer"
        assert AuthToken.objects.filter(user=user).count() == 1
        assert rpc(body["access_token"], "ping").status_code == 200

        # single use
        response = exchange(browser, client_id, code)
        assert response.json()["error"] == "invalid_grant"
        # consent is asked again, even signed in
        assert "Allow this AI client?" in browser.get(url).content.decode()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"code_verifier": "w" * 50},
            {"code_verifier": ""},
            {"redirect_uri": "http://127.0.0.1:5001/callback"},
            {"client_id": "other"},
        ],
    )
    def test_wrong_exchange_burns_the_code(
        self, browser, client_id, make_user, overrides
    ):
        make_user()
        sign_in(browser, authorize_url(client_id))
        code = get_code(browser, client_id)
        response = exchange(browser, client_id, code, **overrides)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_grant"
        assert exchange(browser, client_id, code).status_code == 400
        assert not AuthToken.objects.exists()

    def test_expired_code_and_lost_permission(self, browser, client_id, make_user):
        user = make_user()
        sign_in(browser, authorize_url(client_id))
        code = get_code(browser, client_id)
        AuthorizationCode.objects.update(expires_at=timezone.now())
        assert exchange(browser, client_id, code).status_code == 400
        code = get_code(browser, client_id)
        user.user_permissions.clear()
        assert exchange(browser, client_id, code).status_code == 400
        assert not AuthToken.objects.exists()

    @pytest.mark.parametrize(
        "overrides",
        [
            {"redirect_uri": "https://evil.test/callback"},
            {"redirect_uri": "http://127.0.0.1:5000/other"},
            {"redirect_uri": "http://localhost:5000/callback"},
            {"redirect_uri": None},
            {"client_id": "forged"},
            {"code_challenge": None},
            {"code_challenge_method": "plain"},
            {"response_type": "token"},
            {"resource": "https://other.test/mcp"},
        ],
    )
    def test_invalid_requests_never_redirect(self, browser, client_id, overrides):
        response = browser.get(authorize_url(client_id, **overrides))
        assert response.status_code == 400
        assert "Location" not in response
        assert "Invalid authorization request" in response.content.decode()

    def test_any_loopback_port(self, browser, client_id):
        url = authorize_url(client_id, redirect_uri="http://127.0.0.1:61000/callback")
        assert browser.get(url).status_code == 200

    @pytest.mark.parametrize(
        "uri, accepted",
        [
            ("https://claude.ai/api/mcp/auth_callback", True),
            ("http://localhost:3118/callback", True),
            ("http://[::1]:80/cb", True),
            ("cursor://anysphere.cursor-mcp/oauth/callback", True),
            ("com.example.app:/oauth", True),
            ("http://example.com/cb", False),
            ("http://localhost.evil.test/cb", False),
            ("http://localhost@evil.test/cb", False),
            ("https://evil.test\\@claude.ai/", False),
            ("https:///cb", False),
            ("https://a.test/cb#fragment", False),
            ("http://localhost:x/cb", False),
            ("javascript:alert(1)", False),
            ("JavaScript:alert(1)", False),
            ("data:text/html,x", False),
            ("ms-msdt:/id", False),
            ("/relative", False),
            ("", False),
            (None, False),
        ],
    )
    def test_redirect_uris(self, browser, uri, accepted):
        assert is_acceptable_redirect_uri(uri) is accepted
        assert register(browser, [uri]).status_code == (201 if accepted else 400)

    @pytest.mark.parametrize("body", ["{", "[]", "{}", '{"redirect_uris": []}'])
    def test_malformed_registration(self, browser, body):
        response = browser.post("/mcp/register", body, content_type="application/json")
        assert response.status_code == 400

    def test_desktop_client_redirect(self, browser, make_user):
        make_user()
        uri = "cursor://anysphere.cursor-mcp/oauth/callback"
        client_id = register(browser, [uri]).json()["client_id"]
        url = authorize_url(client_id, redirect_uri=uri)
        sign_in(browser, url)
        response = submit(browser, url, action="deny")
        assert response["Location"].startswith(f"{uri}?error=access_denied&")

    def test_wrong_password(self, browser, client_id, make_user):
        make_user()
        response = submit(
            browser,
            authorize_url(client_id),
            action="login",
            username="alice",
            password="nope",
        )
        assert "Wrong username or password" in response.content.decode()

    @pytest.mark.parametrize("missing", ["view_mcp", "add_mcp"])
    def test_user_without_permission(self, browser, client_id, make_user, missing):
        user = make_user()
        user.user_permissions.remove(Permission.objects.get(codename=missing))
        make_user(username="bob")
        url = authorize_url(client_id)
        sign_in(browser, url)
        for data in ({"action": "approve"}, {"action": "deny"}):
            response = submit(browser, url, **data)
            assert response.status_code == 403
            assert missing in response.content.decode()
        assert not AuthorizationCode.objects.exists()
        # another account can be used without clearing the cookies
        submit(browser, url, action="switch")
        sign_in(browser, url, username="bob")
        assert "Allow this AI client?" in browser.get(url).content.decode()

    def test_csrf(self, browser, client_id, make_user):
        make_user()
        url = authorize_url(client_id)
        sign_in(browser, url)
        response = browser.post(url, {"action": "approve"}, headers={"Origin": PUBLIC})
        assert response.status_code == 403
        for origin in ("https://evil.test", "http://ocs.test", "null"):
            response = submit(browser, url, origin=origin, action="approve")
            assert response.status_code == 403
        assert not AuthorizationCode.objects.exists()
        assert submit(browser, url, action="approve").status_code == 302

    def test_nothing_happens_on_get(self, browser, client_id, make_user):
        make_user()
        url = authorize_url(client_id)
        sign_in(browser, url)
        assert browser.get(f"{url}&action=approve").status_code == 200
        assert not AuthorizationCode.objects.exists()


# --- SSO ---------------------------------------------------------------------


class TestSSO:
    @pytest.fixture(autouse=True)
    def _sso(self, db, settings, local_auth):
        settings.FRONTEND_REDIRECT = "https://front.test"
        method, _ = AuthMethod.objects.update_or_create(
            name="CAS", defaults={"auth_type": "SSO", "enabled": True}
        )
        AuthConfig.objects.filter(auth_method__auth_type="SSO").delete()
        AuthConfig.objects.create(
            auth_method=method,
            enabled=True,
            priority=0,
            config={
                "SERVER_URL": "https://cas.test",
                "LOGIN_ROUTE": "/login",
                "LOGOUT_ROUTE": "/logout",
                "VERSION": 3,
                "AUTO_REDIRECT": 0,
            },
        )

    def callback(self, browser, user):
        if user is not None:
            user.backend = "auth.backends.AuthBackend"
        with patch(
            "auth.auth_view.auth_views.CustomCASBackend.authenticate",
            return_value=user,
        ):
            return browser.get("/callback/?ticket=T")

    def test_sso_ends_on_the_consent(self, browser, client_id, make_user):
        url = authorize_url(client_id)
        assert "Sign in with SSO" in browser.get(url).content.decode()
        response = submit(browser, url, action="sso")
        assert response["Location"].startswith("https://cas.test/login?service=")

        response = self.callback(browser, make_user())
        assert response["Location"] == f"{PUBLIC}{url}"
        # the token meant for the frontend is gone
        assert not AuthToken.objects.exists()
        assert "Allow this AI client?" in browser.get(url).content.decode()
        assert (
            exchange(browser, client_id, get_code(browser, client_id)).status_code
            == 200
        )

    def test_failure_goes_back_to_the_login_page(self, browser, client_id):
        submit(browser, authorize_url(client_id), action="sso")
        response = self.callback(browser, None)
        location = response["Location"].removeprefix(PUBLIC)
        assert "The SSO sign-in failed" in browser.get(location).content.decode()

    def test_normal_login_is_unchanged(self, browser, make_user):
        response = self.callback(browser, make_user())
        assert response["Location"].startswith(
            "https://front.test#token_authentication="
        )
        assert AuthToken.objects.count() == 1
        assert self.callback(Client(), None)["Location"] == "https://front.test"

    def test_abandoned_authorization_does_not_hijack(
        self, browser, client_id, make_user
    ):
        user, url = make_user(), authorize_url(client_id)
        # a normal login started afterwards
        submit(browser, url, action="sso")
        browser.get("/login/sso/start/")
        assert self.callback(browser, user)["Location"].startswith("https://front.test")
        # used once
        submit(browser, url, action="switch")
        submit(browser, url, action="sso")
        assert self.callback(browser, user)["Location"].startswith(PUBLIC)
        assert self.callback(browser, user)["Location"].startswith("https://front.test")
        # expired
        submit(browser, url, action="switch")
        submit(browser, url, action="sso")
        with patch("extensions.mcp.oauth.time.time", return_value=time.time() + 601):
            response = self.callback(browser, user)
        assert response["Location"].startswith("https://front.test")

    def test_disabled_extension_leaves_sso_alone(self, browser, client_id, make_user):
        submit(browser, authorize_url(client_id), action="sso")
        Extension.objects.filter(django_app="mcp").update(enabled=False)
        response = self.callback(browser, make_user())
        assert response["Location"].startswith("https://front.test#")
        assert AuthToken.objects.count() == 1

    def test_oidc_return(self, browser, client_id, make_user):
        """The core swaps the session object while checking the OIDC state."""
        AuthMethod.objects.filter(name="CAS").update(enabled=False)
        method, _ = AuthMethod.objects.update_or_create(
            name="OIDC", defaults={"auth_type": "SSO", "enabled": True}
        )
        AuthConfig.objects.create(
            auth_method=method,
            enabled=True,
            config={
                "CLIENT_ID": "ocs",
                "SCOPES": "openid",
                "AUTHORIZATION_ENDPOINT": "https://idp.test/auth",
                "AUTO_REDIRECT": 0,
            },
        )
        user, url = make_user(), authorize_url(client_id)
        user.backend = "auth.backends.AuthBackend"

        def sso_state():
            location = submit(browser, url, action="sso")["Location"]
            assert location.startswith("https://idp.test/auth?")
            return parse_qs(urlsplit(location).query)["state"][0]

        response = browser.get(f"/callback/?error=access_denied&state={sso_state()}")
        assert response["Location"] == f"{PUBLIC}{url}&sso_error=1"
        state = sso_state()
        with patch("auth.auth_view.auth_views.CustomOIDCBackend") as backend:
            backend.return_value.authenticate.return_value = user
            response = browser.get(f"/callback/?code=c&state={state}")
        assert response["Location"] == f"{PUBLIC}{url}"
        assert not AuthToken.objects.exists()
        assert "Allow this AI client?" in browser.get(url).content.decode()
