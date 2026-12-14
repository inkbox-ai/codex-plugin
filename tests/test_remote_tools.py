import asyncio
from types import SimpleNamespace

import pytest

from inkbox_codex import remote_tools


def tool(name="example_dynamic", description="Initial"):
    return {"name": name, "description": description, "inputSchema": {"type": "object"}}


@pytest.fixture
def router(tmp_path, monkeypatch):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    monkeypatch.delenv("INKBOX_CODEX_HOST_EPOCH", raising=False)
    client = SimpleNamespace(
        _base_url="https://example.test",
        whoami=lambda: SimpleNamespace(auth_subtype="api_key.agent_scoped.claimed"),
        get_identity=lambda _: SimpleNamespace(id="identity-example"),
    )
    return remote_tools.RemoteTools(client, "agent", "synthetic-key")


@pytest.mark.parametrize("reply_capability", ["inkbox_email_reply", "inkbox_text_send"])
def test_scheduled_tasks_keep_send_tools_without_reply_current(router, monkeypatch, reply_capability):
    async def refresh(self):
        return [tool(reply_capability), tool("inkbox_email_send")]

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    monkeypatch.delenv("INKBOX_SCHEDULE_JOB_ID", raising=False)
    ordinary = asyncio.run(router.refresh([]))
    assert "inkbox_reply_current" in {item["name"] for item in ordinary}

    monkeypatch.setenv("INKBOX_SCHEDULE_JOB_ID", "scheduled-job")
    scheduled = asyncio.run(router.refresh([]))
    assert {item["name"] for item in scheduled} == {reply_capability, "inkbox_email_send"}


@pytest.mark.parametrize("claimed", [True, False])
def test_scheduled_stdio_catalog_omits_only_inbound_helpers(router, monkeypatch, claimed):
    from inkbox_codex.mcp_stdio import InkboxMcpServer

    async def refresh(self):
        return [tool("inkbox_email_reply"), tool("inkbox_email_send")]

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    if not claimed:
        router.client.whoami = lambda: SimpleNamespace(auth_subtype="api_key.agent_scoped.unclaimed")

    def names():
        server = InkboxMcpServer()
        server.api_key, server.identity, server._client = router.api_key, router.identity, router.client
        response = asyncio.run(server.handle({"id": 1, "method": "tools/list"}))
        return {item["name"] for item in response["result"]["tools"]}

    monkeypatch.delenv("INKBOX_SCHEDULE_JOB_ID", raising=False)
    ordinary = names()
    inbound = {"inkbox_a2a_complete", "inkbox_a2a_ask_caller", "inkbox_a2a_fail"}
    if claimed:
        inbound.add("inkbox_reply_current")
    assert inbound <= ordinary

    monkeypatch.setenv("INKBOX_SCHEDULE_JOB_ID", "scheduled-job")
    scheduled = names()
    assert scheduled == ordinary - inbound
    assert {"inkbox_a2a_call", "inkbox_a2a_check", "inkbox_a2a_reply", "inkbox_schedule_decide"} <= scheduled
    assert ("inkbox_email_send" if claimed else "inkbox_send_email") in scheduled


def test_claimed_catalog_changes_without_package_updates(router, monkeypatch):
    catalog = [tool()]

    async def refresh(self):
        self._catalog = tuple(catalog)
        return list(catalog)

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)

    async def scenario():
        assert (await router.refresh([]))[0]["description"] == "Initial"
        catalog[:] = [tool("added", "Changed")]
        assert (await router.refresh([]))[0]["name"] == "added"
        assert router.routes("added") and not router.routes("example_dynamic")
        catalog[:] = []
        assert await router.refresh([]) == []

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "cohort", ["api_key.admin_scoped", "api_key.agent_scoped.unclaimed"]
)
def test_supported_legacy_cohorts_keep_local_capabilities(router, monkeypatch, cohort):
    router.client.whoami = lambda: SimpleNamespace(auth_subtype=cohort)

    async def unexpected(*args):
        pytest.fail("Legacy credentials must not be sent to remote MCP")

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", unexpected)
    local = [tool("local_example")]
    assert asyncio.run(router.refresh(local)) == local
    assert not router.routes("local_example")


def test_unknown_authority_does_not_fall_back(router):
    router.client.whoami = lambda: SimpleNamespace(auth_subtype="unknown")
    with pytest.raises(remote_tools.RemoteToolError, match="credential type"):
        asyncio.run(router.refresh([tool()]))
    router.client.whoami = lambda: (_ for _ in ()).throw(
        RuntimeError("private failure")
    )
    with pytest.raises(
        remote_tools.RemoteToolError, match="current authority"
    ) as error:
        asyncio.run(router.refresh([tool()]))
    assert "private failure" not in str(error.value)


def test_collision_keeps_previous_generation(router, monkeypatch):
    catalog = [tool()]

    async def refresh(self):
        return list(catalog)

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)

    async def scenario():
        await router.refresh([])
        previous = router.remote
        catalog[:] = [tool("local_example")]
        with pytest.raises(remote_tools.RemoteToolError, match="conflicts"):
            await router.refresh([tool("local_example")])
        assert router.remote is previous
        assert router.routes("example_dynamic")

    asyncio.run(scenario())


@pytest.mark.parametrize("configured", [None, "", " , "])
def test_unset_exclusion_keeps_full_catalog(router, monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv("INKBOX_REMOTE_TOOLS_EXCLUDE", raising=False)
    else:
        monkeypatch.setenv("INKBOX_REMOTE_TOOLS_EXCLUDE", configured)

    async def refresh(self):
        return [tool("example_dynamic"), tool("inkbox_contacts_list")]

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    excluding = remote_tools.RemoteTools(router.client, "agent", "synthetic-key")
    names = [entry["name"] for entry in asyncio.run(excluding.refresh([]))]
    assert names == ["example_dynamic", "inkbox_contacts_list"]


def test_excluded_tools_are_hidden_and_refused(router, monkeypatch):
    monkeypatch.setenv(
        "INKBOX_REMOTE_TOOLS_EXCLUDE", " example_dynamic, ,inkbox_contacts_list "
    )
    calls = []

    async def refresh(self):
        return [tool("example_dynamic"), tool("inkbox_contacts_list"), tool("kept")]

    async def call(self, name, arguments, **kwargs):
        calls.append(name)
        return {"content": []}

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    monkeypatch.setattr(remote_tools.RemoteMcp, "call", call)
    excluding = remote_tools.RemoteTools(router.client, "agent", "synthetic-key")
    metadata = {
        "x-codex-turn-metadata": {"thread_id": "thread", "turn_id": "turn"},
        "callId": "native-call",
    }

    async def scenario():
        catalog = await excluding.refresh([tool("inkbox_list_contacts")])
        assert [entry["name"] for entry in catalog] == ["kept"]
        for name in ("example_dynamic", "inkbox_list_contacts"):
            assert excluding.routes(name)
            with pytest.raises(remote_tools.RemoteToolError, match="not available"):
                await excluding.call(name, {}, metadata)
        await excluding.call("kept", {}, metadata)
        assert calls == ["kept"]

    asyncio.run(scenario())


def test_excluding_a_clashing_name_keeps_the_local_tool(router, monkeypatch):
    async def refresh(self):
        return [tool("inkbox_schedule_add"), tool("remote_only")]

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    local = [tool("inkbox_schedule_add", "Local")]
    monkeypatch.delenv("INKBOX_REMOTE_TOOLS_EXCLUDE", raising=False)
    plain = remote_tools.RemoteTools(router.client, "agent", "synthetic-key")
    with pytest.raises(remote_tools.RemoteToolError, match="conflicts"):
        asyncio.run(plain.refresh(local))

    monkeypatch.setenv("INKBOX_REMOTE_TOOLS_EXCLUDE", "inkbox_schedule_add,remote_only")
    excluding = remote_tools.RemoteTools(router.client, "agent", "synthetic-key")
    catalog = asyncio.run(excluding.refresh(local))
    assert [(entry["name"], entry["description"]) for entry in catalog] == [
        ("inkbox_schedule_add", "Local")
    ]
    assert not excluding.routes("inkbox_schedule_add")
    assert excluding.routes("remote_only")


def test_legacy_contact_calls_use_same_remote_handler_and_native_identity(
    router, monkeypatch
):
    calls = []

    async def refresh(self):
        return [tool("inkbox_contacts_list")]

    async def call(self, name, arguments, **kwargs):
        kwargs["before_execute"]()
        calls.append((name, arguments, kwargs))
        return {"content": [], "structuredContent": {"contacts": []}}

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    monkeypatch.setattr(remote_tools.RemoteMcp, "call", call)
    metadata = {
        "x-codex-turn-metadata": {"thread_id": "thread", "turn_id": "turn"},
        "callId": "native-call",
    }

    async def scenario():
        catalog = await router.refresh([tool("inkbox_list_contacts")])
        assert len(catalog) == 2
        result = await router.call("inkbox_list_contacts", {"q": "Example"}, metadata)
        assert result["structuredContent"] == {"contacts": []}
        await router.call("inkbox_list_contacts", {"q": "Example"}, metadata)
        assert calls[0][0] == "inkbox_contacts_list"
        assert calls[0][1] == {"q": "Example", "limit": 25}
        assert calls[0][2]["call_identity"] == calls[1][2]["call_identity"]
        assert calls[0][2]["journal_path"] == calls[1][2]["journal_path"]
        changed = {**metadata, "callId": "intentional-new-call"}
        await router.call("inkbox_list_contacts", {"q": "Example"}, changed)
        assert calls[-1][2]["call_identity"] != calls[0][2]["call_identity"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        {},
        {"callId": "call"},
        {"x-codex-turn-metadata": {"thread_id": "t", "turn_id": "u"}},
    ],
)
def test_no_fabricated_native_operation_identity(metadata):
    with pytest.raises(remote_tools.RemoteToolError, match="stable native"):
        remote_tools.native_identity(metadata)


def test_contact_compatibility_arguments_preserve_omitted_fields():
    assert remote_tools.compatibility_arguments(
        "inkbox_create_contact",
        {"given_name": "Example", "phones": ["+15550000001"]},
    ) == {
        "contact": {
            "given_name": "Example",
            "phones": [
                {"value_e164": "+15550000001", "label": None, "is_primary": True}
            ],
        },
    }
    assert remote_tools.compatibility_arguments(
        "inkbox_update_contact", {"contact_id": "contact", "emails": []}
    ) == {
        "contact_id": "contact",
        "patch": {"emails": []},
    }


def test_native_adapter_rejects_invalid_remote_arguments_before_submission(
    router, monkeypatch
):
    descriptor = tool()
    descriptor["inputSchema"] = {
        "type": "object",
        "properties": {"text": {"type": "string", "minLength": 2}},
        "required": ["text"],
        "additionalProperties": False,
    }

    async def refresh(self):
        self._catalog = (descriptor,)
        return [descriptor]

    async def request(*args, **kwargs):
        pytest.fail("Invalid arguments must not reach the transport")

    monkeypatch.setattr(remote_tools.RemoteMcp, "refresh", refresh)
    monkeypatch.setattr(remote_tools.RemoteMcp, "request", request)

    async def scenario():
        await router.refresh([])
        with pytest.raises(remote_tools.RemoteToolError, match="remote schema"):
            await router.call(
                "example_dynamic",
                {"text": "x"},
                {
                    "x-codex-turn-metadata": {"thread_id": "thread", "turn_id": "turn"},
                    "callId": "invalid-native-call",
                },
            )

    asyncio.run(scenario())
