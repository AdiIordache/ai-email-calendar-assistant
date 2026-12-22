"""Whether the Temporal namespace has the search attributes of ``workflows.tags``.

A run that sets one its namespace lacks is stuck: Temporal refuses the step again and again. So a
worker asks once, at its start, and otherwise starts its runs without them.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

from temporalio.api.enums.v1 import IndexedValueType
from temporalio.api.operatorservice.v1 import ListSearchAttributesRequest
from temporalio.client import Client
from temporalio.service import RPCError

from assistant.workflows.tags import ATTRIBUTES

logger = logging.getLogger(__name__)

_RPC_TIMEOUT = timedelta(seconds=10)


async def runs_can_be_tagged(client: Client) -> bool:
    """Whether to set the attributes; one warning that says why not."""
    problem = await tagging_problem(client)
    if problem is not None:
        logger.warning(json.dumps({"event": "runs_not_tagged", "problem": problem}))
    return problem is None


async def tagging_problem(client: Client) -> str | None:
    """Why the runs cannot be tagged and what to do about it; None when they can."""
    request = ListSearchAttributesRequest(namespace=client.namespace)
    try:
        found = await client.operator_service.list_search_attributes(
            request, retry=True, timeout=_RPC_TIMEOUT
        )
    except RPCError as error:
        return f"the search attributes cannot be listed: {error.status.name}"
    types = {
        name: IndexedValueType.Name(kind).removeprefix("INDEXED_VALUE_TYPE_").lower()
        for name, kind in found.custom_attributes.items()
    }
    missing = [name for name in ATTRIBUTES if name not in types]
    wrong = [n for n, kind in ATTRIBUTES.items() if n in types and types[n] != kind.lower()]
    problems = [f"the search attribute {name} is not of type {ATTRIBUTES[name]}" for name in wrong]
    if missing:
        commands = "; ".join(
            f"temporal operator search-attribute create --namespace {client.namespace} "
            f"--name {name} --type {ATTRIBUTES[name]}"
            for name in missing
        )
        problems.append(
            f"no search attribute {', '.join(missing)}: create with {commands}; "
            "then restart the worker"
        )
    return "; ".join(problems) or None
