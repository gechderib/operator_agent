"""Model calls: the router's choices, and reading what each provider answers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
import pytest

from operator_agent.agents import protocol
from operator_agent.agents.context import _fit, _part, memory_score, tokens_of
from operator_agent.domain.enums import ContextSource, ModelRoute
from operator_agent.models import Message, ModelCall, ModelUnavailable, Router, ScriptedModel
from operator_agent.models.claude_cli import ClaudeCli, _read
from operator_agent.models.openrouter import OpenRouter
from operator_agent.models.router import build_router
from operator_agent.registries.agent import ContextPart
from operator_agent.settings import Settings

CALL = ModelCall(route=ModelRoute.EASY, system="Be brief.", messages=(Message("user", "Hi"),))
ALL = dict.fromkeys(ModelRoute, "m")


class Down(ScriptedModel):
    name = "down"

    async def complete(self, call: ModelCall, model: str):  # type: ignore[no-untyped-def]
        self.calls.append(call)
        raise ModelUnavailable("no answer")


async def test_the_next_provider_answers_when_the_first_cannot() -> None:
    first, second = Down(), ScriptedModel(["hello"])
    router = Router([first, second], {"down": ALL, "scripted": ALL})
    reply = await router.complete(CALL)
    assert (reply.text, reply.provider) == ("hello", "scripted")
    assert len(first.calls) == 1


async def test_a_provider_with_no_model_for_the_route_is_skipped() -> None:
    first, second = ScriptedModel(["never"]), ScriptedModel(["hello"])
    second.name = "other"  # type: ignore[misc]
    router = Router([first, second], {"scripted": {ModelRoute.HARD: "big"}, "other": ALL})
    assert (await router.complete(CALL)).text == "hello"
    assert first.calls == []


async def test_turned_off_means_no_call_at_all() -> None:
    model = ScriptedModel(["hello"])
    router = Router([model], {"scripted": ALL}, enabled=False)
    assert not router.ready
    with pytest.raises(ModelUnavailable):
        await router.complete(CALL)
    assert model.calls == []


async def test_when_every_provider_fails_the_reasons_are_given_without_the_prompt() -> None:
    router = Router([Down()], {"down": ALL})
    secret = ModelCall(ModelRoute.EASY, "system words", (Message("user", "prompt words"),))
    with pytest.raises(ModelUnavailable) as caught:
        await router.complete(secret)
    assert "down: no answer" in str(caught.value) and "words" not in str(caught.value)


def test_model_calls_are_off_until_the_owner_turns_them_on() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.models_enabled is False
    assert not build_router(settings).ready
    assert settings.model_provider_list == ["claude_cli", "openrouter"]


def test_the_claude_commands_answer_is_read() -> None:
    line = json.dumps(
        {
            "result": " hello ",
            "is_error": False,
            "total_cost_usd": 0.0123,
            "usage": {"input_tokens": 10, "cache_read_input_tokens": 90, "output_tokens": 5},
        }
    )
    reply = _read(f"some warning\n{line}\n", "haiku")
    assert (reply.text, reply.tokens_in, reply.tokens_out) == ("hello", 100, 5)
    assert reply.cost_usd == Decimal("0.0123") and reply.provider == "claude_cli"


@pytest.mark.parametrize(
    "output", ["", "not json", json.dumps({"result": "", "is_error": False}),
               json.dumps({"result": "x", "is_error": True}), json.dumps([1, 2])],
)  # fmt: skip
def test_a_bad_answer_from_the_claude_command_is_no_answer(output: str) -> None:
    with pytest.raises(ModelUnavailable) as caught:
        _read(output, "haiku")
    assert output[:20] not in str(caught.value) or not output


async def test_a_missing_claude_command_is_unavailable_not_a_crash() -> None:
    cli = ClaudeCli(command="no-such-command-anywhere")
    assert not cli.available()
    with pytest.raises(ModelUnavailable):
        await cli.complete(CALL, "haiku")


async def test_openrouter_sends_the_key_as_a_header_and_reads_the_answer() -> None:
    seen: dict[str, object] = {}

    def answer(request: httpx.Request) -> httpx.Response:
        seen["auth"] = request.headers["authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 2, "cost": 0.0004},
            },
        )

    client = OpenRouter(api_key="k-test", transport=httpx.MockTransport(answer))
    reply = await client.complete(CALL, "some/model")
    assert (reply.text, reply.tokens_in, reply.cost_usd) == ("hello", 7, Decimal("0.0004"))
    assert seen["auth"] == "Bearer k-test"
    assert seen["body"]["messages"][0] == {"role": "system", "content": "Be brief."}  # type: ignore[index]


async def test_openrouter_without_a_key_or_with_an_error_is_unavailable() -> None:
    assert not OpenRouter(api_key=None).available()
    failing = OpenRouter(
        api_key="k-test", transport=httpx.MockTransport(lambda _: httpx.Response(402, text="no"))
    )
    with pytest.raises(ModelUnavailable) as caught:
        await failing.complete(CALL, "some/model")
    assert "402" in str(caught.value) and "k-test" not in str(caught.value)


# --- the step an agent answers with ---------------------------------------------------


def test_a_step_is_read_from_the_first_json_object_in_the_answer() -> None:
    step = protocol.parse(
        'Sure.\n```json\n{"thought": "t", "tool": "read_file", "args": {"path": "a/b"}}\n```'
    )
    assert (step.tool, step.args, step.problem) == ("read_file", {"path": "a/b"}, None)
    finished = protocol.parse('{"done": true, "summary": "ok"}')
    assert finished.done and finished.summary == "ok"


@pytest.mark.parametrize(
    "text", ["just words", "[1, 2]", '{"thought": "no tool"}', '{"tool": "x", "args": "y"}']
)
def test_an_answer_that_is_not_a_step_is_a_problem_not_a_guess(text: str) -> None:
    step = protocol.parse(text)
    assert step.problem and not step.done


# --- what is recalled first, and what is cut ------------------------------------------


def test_memory_is_ranked_by_importance_and_recency() -> None:
    now = datetime(2027, 1, 30, tzinfo=UTC)
    fresh_small = memory_score(3, now - timedelta(days=1), now)
    old_big = memory_score(10, now - timedelta(days=28), now)
    old_small = memory_score(3, now - timedelta(days=28), now)
    fresh_big = memory_score(10, now, now)
    assert fresh_big > old_big > fresh_small > old_small
    # Importance never fades: a stated budget from a month ago still beats small talk.
    assert memory_score(10, now - timedelta(days=365), now) > memory_score(
        5, now - timedelta(days=20), now
    )


def test_a_part_is_cut_to_its_size_unless_it_is_protected() -> None:
    text = "\n".join(f"line {n} of the history" for n in range(200))
    cut, shortened = _fit(text, 50, protected=False)
    assert shortened and tokens_of(cut) <= 50 and cut.endswith("shortened to fit ...]")
    whole, shortened = _fit(text, 50, protected=True)
    assert whole == text and not shortened


def test_an_agents_own_instructions_are_never_cut_whatever_size_its_entry_gives() -> None:
    # The lead's instructions were 568 tokens against a size of 500, and the end was
    # dropped in every run on a real model until the sizes were measured.
    text = "\n".join(f"instruction {n}: do this and never that" for n in range(200))
    role = _part(ContextPart(source=ContextSource.ROLE, budget_tokens=50), text)
    assert role.text == text and not role.shortened
    other = _part(ContextPart(source=ContextSource.SENT_HISTORY, budget_tokens=50), text)
    assert other.shortened
