"""The parts of a request in the shape of OpenAI's Responses API.

On their own because two have to agree on them: the provider, which sends them, and
``tokens``, which counts what will be sent.
"""

import json
from typing import Any

from app.llm.types import OutputSchema, ProviderRequest, ToolSpec


def tool_definition(tool: ToolSpec) -> dict[str, Any]:
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": dict(tool.schema),
        # OpenAI then keeps the arguments to the schema. They are checked all the
        # same: this is a promise of theirs, not a guarantee of ours.
        "strict": True,
    }


def output_format(output: OutputSchema) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "name": output.name,
        "schema": dict(output.schema),
        "strict": True,
    }


def input_items(request: ProviderRequest) -> list[dict[str, Any]]:
    """The conversation so far: the content, then every earlier answer exactly as it
    came, followed by the results of its tool calls."""
    items: list[dict[str, Any]] = [{"role": "user", "content": request.content}]
    for turn in request.turns:
        items.extend(json.loads(turn.answer.items))
        items.extend(
            {
                "type": "function_call_output",
                "call_id": result.call_id,
                "output": result.output,
            }
            for result in turn.results
        )
    return items
