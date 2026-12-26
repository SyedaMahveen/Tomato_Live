"""OpenAI-compatible support model client with bounded order tools."""

import json

import httpx

from app.core.config import Settings
from app.support.tools import OrderSupportTools


class SupportLLMError(Exception):
    """A provider is not configured or failed to return a usable response."""


TOOL_DEFINITIONS = [
    ("get_order_status", "Read the authorized order status, payment, and total from PostgreSQL."),
    ("get_rider_assignment", "Read the rider assignment for this authorized order from PostgreSQL."),
    ("get_rider_location", "Read this order's latest rider location and online state from Redis."),
    ("get_eta", "Calculate an ETA from this order's saved destination and current rider location."),
    ("classify_delay_reason", "Classify the current operational blocker using authorized order facts."),
]


def _tool_specs() -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": name,
                "description": description,
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        }
        for name, description in TOOL_DEFINITIONS
    ]


def get_llm_intent(
    question: str,
    context: dict,
    tools: OrderSupportTools,
    settings: Settings,
) -> str:
    """Ask a model to classify intent and call bounded order tools when useful.

    The model returns only an intent label. Customer-facing claims are rendered
    by server code from trusted tool results, so generated text cannot invent
    status, coordinates, or ETA.
    """

    api_key_secret = settings.support_llm_api_key
    api_key = api_key_secret.get_secret_value().strip() if api_key_secret is not None else ""
    if settings.support_llm_provider != "openai_compatible" or not api_key:
        raise SupportLLMError("Support LLM is not configured")

    url = settings.support_llm_base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    system_prompt = (
        "You are the intent and tool-selection component for Tomato Live order support. "
        "Use only the authorized order facts below and the provided tools. The tools are bound to one "
        "authorized order and accept no order identifiers. Never request another order or reveal secrets. "
        "Do not write a customer-facing answer. Your final response must be a JSON object with exactly one "
        "key, intent, whose value is one of: status, location, eta, delay, payment, total, general. "
        "Choose delay for questions asking why an order is late or delayed.\n\n"
        "Trusted current order facts (JSON):\n" + json.dumps(context, separators=(",", ":"))
    )
    messages: list[dict] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": question},
    ]

    for _ in range(4):
        try:
            response = httpx.post(
                url,
                headers=headers,
                json={
                    "model": settings.support_llm_model,
                    "messages": messages,
                    "tools": _tool_specs(),
                    "tool_choice": "auto",
                },
                timeout=settings.support_llm_timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            message = payload["choices"][0]["message"]
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise SupportLLMError("Support LLM request failed") from exc

        if not isinstance(message, dict):
            raise SupportLLMError("Support LLM returned an invalid message")

        tool_calls = message.get("tool_calls") or []
        if not isinstance(tool_calls, list):
            raise SupportLLMError("Support LLM returned invalid tool calls")
        if not tool_calls:
            content = message.get("content")
            if not isinstance(content, str) or not content.strip():
                raise SupportLLMError("Support LLM returned no intent")
            try:
                intent = json.loads(content).get("intent")
            except (ValueError, AttributeError) as exc:
                raise SupportLLMError("Support LLM returned invalid intent JSON") from exc
            if intent not in {"status", "location", "eta", "delay", "payment", "total", "general"}:
                raise SupportLLMError("Support LLM returned an unsupported intent")
            return intent

        messages.append(message)
        for tool_call in tool_calls:
            if not isinstance(tool_call, dict):
                raise SupportLLMError("Support LLM returned an invalid tool call")
            call_id = tool_call.get("id")
            function = tool_call.get("function") or {}
            name = function.get("name")
            if not isinstance(call_id, str) or not isinstance(name, str):
                raise SupportLLMError("Support LLM returned an invalid tool call")
            # The function name selects only a server-side operation. Arguments from the
            # model are deliberately ignored, so it cannot select another order or rider.
            result = tools.call(name)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": json.dumps(result, separators=(",", ":")),
                }
            )

    raise SupportLLMError("Support LLM exceeded the tool-call limit")
