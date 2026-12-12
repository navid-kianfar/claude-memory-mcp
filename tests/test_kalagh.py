"""Kalagh integrations: key handling, the method allowlist, the confirm gate,
envelope mapping, the CLI's key intake and the registry file's mode."""

import io
import json
import logging
import stat
from pathlib import Path

import httpx
import pytest

from memory_mcp import kalagh_cli
from memory_mcp.config import settings
from memory_mcp.db import registry
from memory_mcp.providers import kalagh
from memory_mcp.tools import kalagh as tools

API_KEY = "kalagh-test-key-0123456789abcdefSECRET"
BASE_URL = "https://kalagh.test"
SPEC_PATH = Path.home() / "projects/achasoft.kalagh/contracts/openapi/provider-api.json"


class FakeProvider:
    """A Kalagh deployment: records what it received, answers from `routes`."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, httpx.Response] = {
            "/api/kalagh/health": httpx.Response(200, json={"status": "ok"}),
            "/api/kalagh/info": httpx.Response(
                200, json={"platform": 2, "platformName": "WhatsappPersonal"}
            ),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get(request.url.path)
        if route is not None:
            return route
        return httpx.Response(404, json={"success": False, "error": "Not found", "code": 404})

    def guarded(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "POST"]


@pytest.fixture
def provider(monkeypatch):
    fake = FakeProvider()
    transport = httpx.MockTransport(fake.handle)
    real_init = httpx.Client.__init__

    def patched(self, *args, **kwargs):
        kwargs["transport"] = transport
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "__init__", patched)
    return fake


@pytest.fixture
def integration():
    kalagh.add_integration("whatsapp-test", BASE_URL, API_KEY, label="test")
    return "whatsapp-test"


def _text(value) -> str:
    return json.dumps(value, default=str)


class TestAllowlist:
    def test_unknown_method_is_refused_without_a_request(self, provider, integration):
        answer = tools.kalagh_call(integration, "admin/drop-everything", {})
        assert answer["code"] == "method_not_allowed"
        assert provider.requests == []

    def test_path_traversal_is_not_a_method(self, provider, integration):
        answer = tools.kalagh_call(integration, "../health", {})
        assert answer["code"] == "method_not_allowed"
        assert provider.requests == []

    def test_multipart_route_is_not_offered(self):
        assert "messages/send-media" not in kalagh.catalogue()

    def test_allowed_method_posts_to_its_path_with_the_key_header(self, provider, integration):
        provider.routes["/api/kalagh/chats/list"] = httpx.Response(
            200, json={"chats": [], "total": 0}
        )
        answer = tools.kalagh_call(integration, "chats/list", {"channelId": "c1", "limit": 5})
        assert answer == {"data": {"chats": [], "total": 0}}
        sent = provider.guarded()[0]
        assert sent.url == httpx.URL(f"{BASE_URL}/api/kalagh/chats/list")
        assert sent.headers["x-api-key"] == API_KEY
        assert API_KEY not in str(sent.url)
        assert json.loads(sent.content) == {"channelId": "c1", "limit": 5}

    def test_every_gated_method_is_on_the_allowlist(self):
        known = set(kalagh.catalogue())
        assert kalagh.DESTRUCTIVE_METHODS <= known
        assert kalagh.REACHES_CONTACTS_METHODS <= known

    @pytest.mark.skipif(not SPEC_PATH.exists(), reason="Kalagh OpenAPI document not on this machine")
    def test_shipped_catalogue_matches_the_openapi_document(self):
        spec = json.loads(SPEC_PATH.read_text())
        fresh = kalagh.build_catalogue(spec)
        shipped = json.loads(
            (Path(kalagh.__file__).parent / kalagh.CATALOGUE_RESOURCE).read_text()
        )
        assert shipped["methods"] == fresh["methods"], (
            "regenerate with scripts/gen_kalagh_methods.py"
        )
        assert shipped["types"] == fresh["types"]


class TestConfirmGate:
    @pytest.mark.parametrize("method", sorted(kalagh.DESTRUCTIVE_METHODS))
    def test_destructive_method_needs_confirm(self, provider, integration, method):
        answer = tools.kalagh_call(integration, method, {"id": "c1"})
        assert answer["code"] == "confirm_required"
        assert provider.guarded() == []

    def test_confirmed_destructive_method_is_sent(self, provider, integration):
        provider.routes["/api/kalagh/channels/delete"] = httpx.Response(200, json={"success": True})
        answer = tools.kalagh_call(integration, "channels/delete", {"id": "c1"}, confirm=True)
        assert answer == {"data": {"success": True}}
        assert len(provider.guarded()) == 1

    def test_tool_description_names_the_methods_that_reach_people(self):
        doc = tools.kalagh_call.__doc__ or ""
        assert "REACHES REAL CONTACTS" in doc
        for method in ("messages/send", "reply", "forward", "react", "mark-as-read"):
            assert method in doc


class TestEnvelope:
    def test_provider_error_maps_to_code_and_status(self, provider, integration):
        provider.routes["/api/kalagh/chats/get"] = httpx.Response(
            404, json={"success": False, "error": "Chat not found", "code": 404}
        )
        answer = tools.kalagh_call(integration, "chats/get", {"chatId": "x"})
        assert answer == {"error": "Chat not found", "code": "http_404", "status": 404}

    def test_success_false_in_a_200_is_still_an_error(self, provider, integration):
        provider.routes["/api/kalagh/chats/get"] = httpx.Response(
            200, json={"success": False, "error": "Chat not found", "code": 404}
        )
        answer = tools.kalagh_call(integration, "chats/get", {"chatId": "x"})
        assert answer["code"] == "http_404"

    def test_non_json_answer_is_reported(self, provider, integration):
        provider.routes["/api/kalagh/chats/get"] = httpx.Response(200, text="<html>")
        answer = tools.kalagh_call(integration, "chats/get", {"chatId": "x"})
        assert answer["code"] == "invalid_response"

    def test_redirect_is_not_followed(self, provider, integration):
        provider.routes["/api/kalagh/chats/list"] = httpx.Response(
            302, headers={"location": "https://elsewhere.test/steal"}
        )
        answer = tools.kalagh_call(integration, "chats/list", {"channelId": "c"})
        assert answer["code"] == "http_302"
        assert all(r.url.host == "kalagh.test" for r in provider.requests)

    def test_oversized_body_is_refused_locally(self, provider, integration):
        big = "x" * (kalagh.DEFAULT_BODY_LIMIT_BYTES + 1)
        answer = tools.kalagh_call(integration, "messages/search", {"query": big})
        assert answer["code"] == "payload_too_large"
        assert provider.guarded() == []

    def test_media_route_has_the_larger_limit(self):
        assert kalagh.catalogue()["media/probe"].body_limit == kalagh.MEDIA_BODY_LIMIT_BYTES

    def test_unknown_integration(self, provider):
        answer = tools.kalagh_call("nope", "chats/list", {})
        assert answer["code"] == "unknown_integration"

    def test_timeout_is_a_clean_error(self, monkeypatch, integration):
        def handler(request):
            raise httpx.ReadTimeout("slow", request=request)

        transport = httpx.MockTransport(handler)
        real_init = httpx.Client.__init__
        monkeypatch.setattr(
            httpx.Client, "__init__",
            lambda self, *a, **kw: real_init(self, *a, **{**kw, "transport": transport}),
        )
        answer = tools.kalagh_call(integration, "chats/list", {"channelId": "c"})
        assert answer["code"] == "timeout"


class TestKeyNeverLeaks:
    def test_integrations_show_only_the_fingerprint(self, provider, integration):
        answer = tools.kalagh_integrations()
        row = answer["integrations"][0]
        assert row["key"] == f"…{API_KEY[-4:]}"
        assert row["health"]["data"] == {"status": "ok"}
        assert row["info"]["data"]["platformName"] == "WhatsappPersonal"
        assert API_KEY not in _text(answer)

    def test_public_probes_send_no_key(self, provider, integration):
        tools.kalagh_integrations()
        assert provider.requests
        assert all("x-api-key" not in r.headers for r in provider.requests)

    def test_unreachable_probe_is_reported_per_row(self, monkeypatch, integration):
        def handler(request):
            raise httpx.ConnectError("refused", request=request)

        transport = httpx.MockTransport(handler)
        real_init = httpx.Client.__init__
        monkeypatch.setattr(
            httpx.Client, "__init__",
            lambda self, *a, **kw: real_init(self, *a, **{**kw, "transport": transport}),
        )
        row = tools.kalagh_integrations()["integrations"][0]
        assert row["health"]["code"] == "unreachable"

    def test_echoed_key_in_an_error_is_redacted(self, provider, integration, caplog):
        provider.routes["/api/kalagh/chats/list"] = httpx.Response(
            401, json={"success": False, "error": f"Invalid API key {API_KEY}", "code": 401}
        )
        with caplog.at_level(logging.DEBUG):
            answer = tools.kalagh_call(integration, "chats/list", {"channelId": "c"})
        assert answer["status"] == 401
        assert API_KEY not in _text(answer)
        assert API_KEY[-4:] in answer["error"]
        assert API_KEY not in caplog.text

    def test_no_log_line_carries_the_key(self, provider, integration, caplog):
        provider.routes["/api/kalagh/channels/list"] = httpx.Response(
            200, json={"channels": [], "total": 0}
        )
        with caplog.at_level(logging.DEBUG):
            tools.kalagh_integrations()
            tools.kalagh_call(integration, "channels/list", {})
            kalagh.check(integration)
        assert caplog.records
        assert API_KEY not in caplog.text

    def test_no_tool_accepts_a_key(self):
        import inspect

        for _, function in tools.TOOLS:
            names = set(inspect.signature(function).parameters)
            assert not names & {"key", "api_key", "token", "secret"}

    def test_check_reports_auth_without_the_key(self, provider, integration):
        provider.routes["/api/kalagh/channels/list"] = httpx.Response(
            200, json={"channels": [{"id": "c1"}], "total": 3}
        )
        report = kalagh.check(integration)
        assert report["auth"] == {"ok": True, "channels_total": 3}
        assert json.loads(provider.guarded()[0].content) == {"page": 1, "limit": 1}
        assert API_KEY not in _text(report)


class TestIntegrationStore:
    def test_plain_http_to_a_remote_host_is_refused(self):
        with pytest.raises(kalagh.KalaghError) as caught:
            kalagh.add_integration("x", "http://kalagh.example.com", API_KEY)
        assert caught.value.code == "insecure_url"

    def test_url_with_credentials_is_refused(self):
        with pytest.raises(kalagh.KalaghError):
            kalagh.add_integration("x", "https://user:pw@kalagh.example.com", API_KEY)

    def test_remove_forgets_the_key(self, integration):
        assert kalagh.remove_integration(integration) is True
        assert kalagh.stored_key_label(integration) is None
        assert kalagh.list_integrations() == ()


class TestCli:
    def test_add_reads_the_key_from_stdin(self, monkeypatch, capsys):
        monkeypatch.setattr("sys.stdin", io.StringIO(API_KEY + "\n"))
        kalagh_cli.main(["add", "wa", "--url", BASE_URL, "--stdin"])
        out = capsys.readouterr().out
        assert API_KEY not in out
        assert kalagh.stored_key_label("wa") == f"…{API_KEY[-4:]}"

    def test_add_prompts_without_echo(self, monkeypatch, capsys):
        prompts: list[str] = []

        def fake_getpass(prompt):
            prompts.append(prompt)
            return API_KEY

        monkeypatch.setattr(kalagh_cli.getpass, "getpass", fake_getpass)
        kalagh_cli.main(["add", "wa", "--url", BASE_URL])
        assert len(prompts) == 1
        assert API_KEY not in capsys.readouterr().out

    @pytest.mark.parametrize("argv", [
        ["add", "wa", "--url", BASE_URL, "--key", API_KEY],
        ["add", "wa", "--url", BASE_URL, "--api-key", API_KEY],
        ["add", "wa", "--url", BASE_URL, "--token", API_KEY],
        ["add", "wa", "--url", BASE_URL, API_KEY],
        ["add", "wa", "--url", BASE_URL, f"--key={API_KEY}"],
    ])
    def test_a_key_on_argv_is_rejected(self, argv, monkeypatch):
        monkeypatch.setattr(
            kalagh_cli.getpass, "getpass",
            lambda prompt: pytest.fail("prompted despite an argv error"),
        )
        with pytest.raises(SystemExit) as caught:
            kalagh_cli.main(argv)
        assert caught.value.code != 0
        assert kalagh.list_integrations() == ()

    def test_list_shows_the_fingerprint_only(self, integration, capsys):
        kalagh_cli.main(["list"])
        out = capsys.readouterr().out
        assert integration in out
        assert API_KEY not in out

    def test_remove(self, integration, capsys):
        kalagh_cli.main(["remove", integration])
        assert kalagh.list_integrations() == ()

    def test_test_command_exits_nonzero_on_bad_key(self, provider, integration, capsys):
        provider.routes["/api/kalagh/channels/list"] = httpx.Response(
            401, json={"success": False, "error": "Invalid API key", "code": 401}
        )
        with pytest.raises(SystemExit) as caught:
            kalagh_cli.main(["test", integration])
        assert caught.value.code == 1
        out = capsys.readouterr().out
        assert "Invalid API key" in out
        assert API_KEY not in out


class TestRegistryFileMode:
    def test_new_registry_is_owner_only(self):
        registry.get_setting("anything")
        mode = stat.S_IMODE(settings.registry_path.stat().st_mode)
        assert mode == 0o600

    def test_existing_world_readable_registry_is_tightened(self):
        settings.registry_path.parent.mkdir(parents=True, exist_ok=True)
        settings.registry_path.touch(mode=0o644)
        settings.registry_path.chmod(0o644)
        registry._private_paths.discard(str(settings.registry_path))
        registry.set_setting("k", "v")
        mode = stat.S_IMODE(settings.registry_path.stat().st_mode)
        assert mode == 0o600


class TestRegistration:
    def test_register_adds_the_extended_tools(self):
        from fastmcp import FastMCP

        server = FastMCP("kalagh-test")
        tools.register(server)
        import asyncio

        listed = asyncio.run(server.list_tools())
        names = {tool.name for tool in listed}
        assert names == {
            "kalagh_integrations", "kalagh_methods", "kalagh_call",
            "kalagh_aliases", "kalagh_forget",
        }


class TestMethods:
    def test_query_filters_and_returns_nested_types(self):
        answer = tools.kalagh_methods("messages/send")
        methods = {row["method"] for row in answer["methods"]}
        assert "messages/send" in methods
        assert "MessageContentDto" in answer["types"]

    def test_listing_flags_destructive_and_contact_methods(self):
        rows = {row["method"]: row for row in tools.kalagh_methods()["methods"]}
        assert rows["channels/delete"]["destructive"] is True
        assert rows["messages/send"]["reaches_contacts"] is True
        assert rows["chats/list"]["destructive"] is False


class TestKeyHandling:
    def test_a_short_key_is_refused(self):
        with pytest.raises(kalagh.KalaghError) as caught:
            kalagh.validate_api_key("x" * (kalagh.MIN_API_KEY_LENGTH - 1))
        assert caught.value.code == "invalid_key"

    def test_the_label_shows_only_the_last_four(self):
        key = "abcdefghij0123456789WXYZ"

        assert kalagh.key_label(key) == "…WXYZ"
        assert kalagh.redact(f"echo {key}!", key) == "echo <key …WXYZ>!"
