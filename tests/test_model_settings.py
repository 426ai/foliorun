"""Native SDK settings and explicit, public deployment binding identity."""

import json

import httpx
import pytest
from pydantic import ValidationError
from pydantic_ai.profiles.openai import OpenAIModelProfile
from test_truncation import completion, model_factory

from foliorun import InlineScheduler, Profile, Runtime, RuntimeConfig, RuntimeFault
from foliorun.adapters.pydantic_ai import (
    PydanticHarness,
    openai_compatible_model,
    openai_compatible_profile,
)
from foliorun.contracts import canonical, digest


def test_profile_has_new_identity_and_no_native_settings_fields(case):
    data = case.profile.model_dump()
    assert data["schema_version"] == "0.4"
    assert digest(canonical(case.profile)) == case.profile.ref().sha256
    assert Profile.model_validate_json(canonical(case.profile)).ref() == case.profile.ref()
    assert case.profile.ref().sha256 != (
        "cbe3ef8c38bcf2066555a57b787ab43cc7c299626e09b98ecd0d7464f97f45c9"
    )
    with pytest.raises(ValidationError, match="profile_requires_explicit_reconfiguration"):
        Profile.model_validate(data | {"schema_version": "0.3"})
    for field in ("model_settings", "api_key", "image_manifest", "skills_manifest"):
        with pytest.raises(ValidationError) as error:
            Profile.model_validate(data | {field: "fictional-private-marker"})
        assert "fictional-private-marker" not in str(error.value)
    for field in ("model", "image"):
        with pytest.raises(ValidationError, match="Field required"):
            Profile.model_validate({name: value for name, value in data.items() if name != field})
        with pytest.raises(ValidationError, match="invalid_reference"):
            Profile.model_validate(data | {field: " "})


@pytest.mark.parametrize(
    "settings, expected_max, effort",
    [
        (None, None, None),
        ({}, None, None),
        ({"max_tokens": 1800}, 1800, None),
        ({"max_tokens": 12345, "thinking": "low"}, 12345, "low"),
        ({"thinking": False}, None, "none"),
    ],
)
async def test_host_model_settings_survive_real_harness_to_native_wire(
    case, settings, expected_max, effort
):
    payloads = []

    def serve(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json=completion())

    case.executor.harness = PydanticHarness(
        model_factory=model_factory(
            serve,
            settings=settings,
            profile=OpenAIModelProfile(
                supports_thinking=True,
                openai_reasoning_efforts=("none", "low", "medium", "high"),
            ),
        )
    )
    result = await case.runtime.run(
        prompt="Fictional settings", vfs=case.vfs, tools=case.tools, idempotency_key="wire"
    )
    assert result.error == "model_output_truncated"
    assert len(payloads) == 1
    payload = payloads[0]
    assert payload.get("max_completion_tokens") == expected_max
    assert "max_tokens" not in payload
    assert payload.get("reasoning_effort") == effort
    assert payload["model"] == case.profile.model
    assert not {"provider", "temperature", "thinking", "reasoning"}.intersection(payload)


async def test_binding_version_change_conflicts_with_old_idempotency_and_session(case):
    kwargs = {
        "prompt": "Fictional binding",
        "vfs": case.vfs,
        "tools": case.tools,
        "session_id": "synthetic-binding",
        "idempotency_key": "binding",
    }
    first = await case.runtime.submit(**kwargs)
    assert (await case.runtime.wait(first)).status == "SUCCEEDED"
    assert await case.runtime.submit(**kwargs) == first
    case.profile = Profile.model_validate(case.profile.model_dump() | {"version": "new-route"})
    case.bindings.install_profile(case.profile)
    case.runtime.config = RuntimeConfig(case.profile, case.scheduler)
    with pytest.raises(RuntimeFault, match="^idempotency_conflict$"):
        await case.runtime.submit(**kwargs)
    with pytest.raises(RuntimeFault, match="^session_binding_mismatch$"):
        await case.runtime.submit(
            **(kwargs | {"idempotency_key": "next-binding", "session_revision": 1})
        )
    result = await case.runtime.run(
        **(kwargs | {"idempotency_key": "new-binding", "session_id": "synthetic-new-binding"})
    )
    assert result.status == "SUCCEEDED"


def test_openai_compatible_profile_merges_without_mutating_inputs():
    base = OpenAIModelProfile(openai_chat_supports_max_completion_tokens=False)
    snapshot = dict(base)
    merged = openai_compatible_profile(
        base,
        supports_json_object_output=True,
        supports_forced_tool_choice=False,
    )
    assert base == snapshot
    assert merged["supports_tools"] is True
    assert merged["supports_json_schema_output"] is True
    assert merged["supports_json_object_output"] is True
    assert merged["supports_forced_tool_choice"] is False
    assert merged["openai_chat_supports_max_completion_tokens"] is False

    # Callable ModelProfileSpec composition also preserves immutability.
    default_profile = {"supports_tools": False, "supports_thinking": True}
    default_copy = dict(default_profile)
    resolver = openai_compatible_profile(
        lambda d: {**d, "openai_chat_supports_max_completion_tokens": False},
        supports_tools=True,
        supports_json_schema_output=True,
    )
    assert callable(resolver)
    resolved = resolver(default_profile)
    assert default_profile == default_copy
    assert resolved["supports_tools"] is True
    assert resolved["supports_json_schema_output"] is True
    assert resolved["supports_thinking"] is True
    assert resolved["openai_chat_supports_max_completion_tokens"] is False

    # Base callback may supply openai_chat_thinking_field while override selects "field".
    field_resolver = openai_compatible_profile(
        lambda d: {**d, "openai_chat_thinking_field": "reasoning_content"},
        openai_chat_send_back_thinking_parts="field",
    )
    assert callable(field_resolver)
    merged_field = field_resolver(default_profile)
    assert merged_field["openai_chat_thinking_field"] == "reasoning_content"
    assert merged_field["openai_chat_send_back_thinking_parts"] == "field"

    incomplete_resolver = openai_compatible_profile(
        lambda d: dict(d),
        openai_chat_send_back_thinking_parts="field",
    )
    with pytest.raises(RuntimeFault, match="^invalid_model_binding$"):
        incomplete_resolver(default_profile)

    for invalid_kwargs in (
        {"supports_tools": "yes"},
        {"supports_json_schema_output": 1},
        {"openai_chat_send_back_thinking_parts": "field"},
    ):
        with pytest.raises(RuntimeFault, match="^invalid_model_binding$"):
            openai_compatible_profile(**invalid_kwargs)
    with pytest.raises(RuntimeFault, match="^invalid_model_binding$"):
        openai_compatible_profile("not-a-mapping")


async def test_openai_compatible_model_overrides_gateway_capabilities_end_to_end(case, caplog):
    from openai import AsyncOpenAI
    from pydantic_ai.models.openai import OpenAIChatModel
    from pydantic_ai.providers.openai import OpenAIProvider

    # Conservative gateway base profiles (or unknown third-party provider tables)
    # may disable tool/schema capabilities; openai_compatible_model layers explicit
    # overrides on top without mutating the caller's base profile dictionary.
    model_name = "fictional-gateway-model-v1"
    secret_key = "fictional-gateway-secret-key"
    endpoint = "https://gateway.example.test/v1"
    conservative_base = OpenAIModelProfile(
        supports_tools=False,
        supports_json_schema_output=False,
        openai_chat_supports_max_completion_tokens=False,
    )
    base_snapshot = dict(conservative_base)
    baseline_client = AsyncOpenAI(
        api_key=secret_key,
        base_url=endpoint,
        max_retries=0,
        http_client=httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(500))
        ),
    )
    try:
        baseline = OpenAIChatModel(
            model_name,
            provider=OpenAIProvider(openai_client=baseline_client),
            profile=conservative_base,
        )
        assert baseline.profile["supports_tools"] is False
        assert baseline.profile["supports_json_schema_output"] is False
    finally:
        await baseline_client.close()

    requests = []

    def serve(request):
        payload = json.loads(request.content)
        requests.append(payload)
        assert payload["model"] == model_name
        assert "max_tokens" in payload and "max_completion_tokens" not in payload
        assert {"lookup_record", "submit_result"} <= {
            tool["function"]["name"] for tool in payload["tools"]
        }
        if len(requests) == 1:
            msg = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "call-submit",
                        "type": "function",
                        "function": {
                            "name": "submit_result",
                            "arguments": '{"files":["/output/synthetic.bin"]}',
                        },
                    }
                ],
            }
            reason = "tool_calls"
        else:
            msg = {"role": "assistant", "content": "Submitted"}
            reason = "stop"
        return httpx.Response(
            200,
            json={
                "id": "fictional-gateway-resp",
                "model": model_name,
                "object": "chat.completion",
                "created": 0,
                "choices": [{"index": 0, "finish_reason": reason, "message": msg}],
            },
        )

    case.profile = Profile.model_validate(case.profile.model_dump() | {"model": model_name})
    case.bindings.install_profile(case.profile)
    created_clients = []

    def factory():
        pair = openai_compatible_model(
            model_name,
            api_key=secret_key,
            base_url=endpoint,
            timeout=30,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(serve), trust_env=False),
            settings={"max_tokens": 2048},
            profile=conservative_base,
        )
        assert conservative_base == base_snapshot
        created_clients.append(pair[0])
        assert pair[1].profile["supports_tools"] is True
        assert pair[1].profile["supports_json_schema_output"] is True
        assert pair[1].profile["openai_chat_supports_max_completion_tokens"] is False
        return pair

    case.executor.harness = PydanticHarness(model_factory=factory)
    scheduler = InlineScheduler(case.executor)
    runtime = Runtime(
        config=RuntimeConfig(case.profile, scheduler),
        bindings=case.bindings,
        store=case.store,
    )
    result = await runtime.run(
        prompt="Fictional gateway tool run",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="gateway-o1-mini",
    )
    assert result.status == "SUCCEEDED", result.error
    assert len(requests) == 2
    assert len(created_clients) == 1 and created_clients[0].is_closed()
    assert secret_key not in result.model_dump_json() + caplog.text

    for bad_kwargs in (
        {"model_name": " ", "api_key": secret_key, "base_url": endpoint},
        {"model_name": model_name, "api_key": " ", "base_url": endpoint},
        {"model_name": model_name, "api_key": secret_key, "base_url": ""},
    ):
        with pytest.raises(RuntimeFault, match="^invalid_model_binding$") as exc_info:
            openai_compatible_model(**bad_kwargs)
        assert secret_key not in str(exc_info.value)
