"""Sentry setup and Agent Tracing spans: one agent span per memo, one tool span per API call, one chat span per model call.

Tracing is off unless SENTRY_DSN is set, so the app runs the same without a Sentry account.
"""

import json
import logging
import os
import re
from contextlib import contextmanager

import sentry_sdk
import sentry_sdk.traces
from sentry_sdk import logger
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.traces import SpanStatus

from . import __version__

AGENT = "SwapSentry memo agent"


def init() -> bool:
    """Start the Sentry SDK if SENTRY_DSN is set. Returns whether it started."""
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return False
    sentry_sdk.init(
        dsn=dsn,
        release=f"swapsentry@{__version__}",
        environment=os.environ.get("SENTRY_ENVIRONMENT", "development"),
        traces_sample_rate=float(os.environ.get("SENTRY_TRACES_SAMPLE_RATE", "1.0")),
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
        ca_certs=os.environ.get("SSL_CERT_FILE") or None,
        # The app's own warnings and errors (including watch-mode skips) go to Sentry Logs next to the traces.
        integrations=[LoggingIntegration(level=logging.WARNING)],
        _experiments={"agent_setup_complete": True},
    )
    return True


def tool_name(source: str, path: str) -> str:
    """A low-cardinality tool name: the endpoint with addresses replaced, e.g. coingecko.tokens/{id}/info."""
    shape = re.sub(r"/[1-9A-HJ-NP-Za-km-z]{32,44}(?=/|$)", "/{id}", "/" + path).strip("/")
    return f"{source}.{shape}"


def _text(messages: list[dict]) -> str:
    return json.dumps([{"role": m["role"], "parts": [{"type": "text", "content": m["content"]}]} for m in messages])


@contextmanager
def agent_span(task: str):
    """The whole memo run: gather facts (tools), decide, write (model), check (tools again).

    A memo started outside any request (the CLI, watch mode) gets its own trace, so each run reads on its own."""
    if sentry_sdk.get_current_span() is None:
        sentry_sdk.traces.new_trace()
    with sentry_sdk.start_span(name=f"invoke_agent {AGENT}", attributes={
        "sentry.op": "gen_ai.invoke_agent",
        "gen_ai.operation.name": "invoke_agent",
        "gen_ai.agent.name": AGENT,
        "gen_ai.input.messages": _text([{"role": "user", "content": task}]),
    }) as span:
        yield span


@contextmanager
def tool_span(source: str, path: str, params: dict, phase: str, parent=None):
    """One CoinGecko or Jupiter call. phase is gather (memo facts) or recheck (the checker's fresh copy).

    parent: the agent span, passed in by calls that run on worker threads so they sit side by side under it."""
    name = tool_name(source, path)
    extra = {"parent_span": parent} if parent is not None else {}
    with sentry_sdk.start_span(name=f"execute_tool {name}", **extra, attributes={
        "sentry.op": "gen_ai.execute_tool",
        "gen_ai.operation.name": "execute_tool",
        "gen_ai.tool.name": name,
        "gen_ai.tool.type": "function",
        "gen_ai.agent.name": AGENT,
        "gen_ai.tool.call.arguments": json.dumps({"path": path, "params": params}),
        "swapsentry.phase": phase,
    }) as span:
        yield span


@contextmanager
def chat_span(model: str, messages: list[dict], attempt: int):
    """One chat completion. The system prompt goes in system_instructions, the rest in input messages."""
    system = [m["content"] for m in messages if m["role"] == "system"]
    with sentry_sdk.start_span(name=f"chat {model}", attributes={
        "sentry.op": "gen_ai.chat",
        "gen_ai.operation.name": "chat",
        "gen_ai.provider.name": "gcp.gemini" if model.startswith("gemini") else "openai",
        "gen_ai.request.model": model,
        "gen_ai.request.temperature": 0.2,
        "gen_ai.agent.name": AGENT,
        "gen_ai.system_instructions": "\n".join(system),
        "gen_ai.input.messages": _text([m for m in messages if m["role"] != "system"]),
        "swapsentry.attempt": attempt,
    }) as span:
        yield span


def record_chat(span, body: dict) -> None:
    """Response model, output text and token counts from an OpenAI-style chat completion body."""
    choice = body["choices"][0]
    usage = body.get("usage") or {}
    span.set_attribute("gen_ai.response.model", body.get("model") or span.get_attributes()["gen_ai.request.model"])
    if body.get("id"):
        span.set_attribute("gen_ai.response.id", body["id"])
    span.set_attribute("gen_ai.output.messages", _text([{"role": "assistant", "content": choice["message"]["content"]}]))
    span.set_attribute("gen_ai.response.finish_reasons", json.dumps([choice.get("finish_reason")]))
    for ours, theirs in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens"),
                         ("total_tokens", "total_tokens")):
        if usage.get(theirs) is not None:
            span.set_attribute(f"gen_ai.usage.{ours}", usage[theirs])
    reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
    if reasoning:
        span.set_attribute("gen_ai.usage.reasoning.output_tokens", reasoning)


def fail(span, error_type: str) -> None:
    span.status = SpanStatus.ERROR.value
    span.set_attribute("error.type", error_type)


def writer_rejected(turn: int, problems: list[str]) -> None:
    """The writer's output broke a rule, so the model is asked again: count it on the agent span and log why."""
    span = sentry_sdk.get_current_span()
    if span is not None:
        span.set_attribute("swapsentry.writer.rejected_turns", turn)
    logger.warning("memo writer turn {turn} rejected: {count} problems: {problems}",
                   turn=turn, count=len(problems), problems=json.dumps(problems)[:500])
