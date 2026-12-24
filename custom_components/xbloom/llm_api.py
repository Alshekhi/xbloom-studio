"""The integration's AI tools, as a Home Assistant LLM API.

Registered under the id `xbloom`, so Home Assistant's MCP server serves it at
`/api/mcp/xbloom` and conversation agents can select it. The API is rebuilt on
every request, so a tool's description always reflects the present: the
`coffee_lab` tool appears only while Coffee Lab is switched on, and names the
bags there are now.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.util.json import JsonObjectType

from . import tool_coffee_lab, tool_xbloom
from .coffee_lab.lab import STORE_UNREACHABLE, CoffeeLab
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

API_ID = DOMAIN

# Home Assistant 2026.10 added `ToolResult`, and from 2027.11 a tool must
# return one. The integration supports 2026.8 on, where a tool returns its
# facts as they are, so a result is wrapped only where there is something to
# wrap it in.
_TOOL_RESULT = getattr(llm, "ToolResult", None)


def _result(facts: JsonObjectType) -> Any:
    return _TOOL_RESULT(data=facts) if _TOOL_RESULT is not None else facts


API_PROMPT = (
    "Use the xbloom tool to control the xBloom Studio coffee machine. Its "
    "results are facts for you to put into words; a refused call says why."
)


class XBloomTool(llm.Tool):
    """The machine: recipes, brewing, and every module on its own."""

    name = "xbloom"
    # Which integration provides the tool, as Home Assistant 2026.10 and later
    # asks every tool to say (required from 2027.10). Older versions ignore it.
    integration = DOMAIN

    def __init__(self, lab: CoffeeLab | None = None, targets: tuple[str, ...] = ()) -> None:
        self._lab = lab
        self.description = tool_xbloom.describe(lab_on=lab is not None, targets=targets)
        self.parameters = tool_xbloom.parameters(lab_on=lab is not None)

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> Any:
        # Home Assistant does not validate a tool's arguments before calling
        # it, so the schema is applied here: types coerced, unknown keys
        # refused, then what the action itself cannot run without.
        args: dict[str, Any] = self.parameters(tool_input.tool_args)
        action = args.pop("action")
        tool_xbloom.check_arguments(action, args)
        machine = tool_xbloom.Machine(hass, llm_context.context, self._lab)
        return _result(await tool_xbloom.ACTIONS[action].run(machine, args))


class CoffeeLabTool(llm.Tool):
    """The bags of coffee, and what was brewed from them."""

    name = "coffee_lab"
    integration = DOMAIN

    def __init__(self, lab: CoffeeLab, description: str) -> None:
        self._lab = lab
        self.description = description
        self.parameters = tool_coffee_lab.parameters()

    async def async_call(
        self, hass: HomeAssistant, tool_input: llm.ToolInput, llm_context: llm.LLMContext
    ) -> Any:
        args: dict[str, Any] = self.parameters(tool_input.tool_args)
        action = args.pop("action")
        return _result(await tool_coffee_lab.run(self._lab, action, args))


class XBloomAPI(llm.API):
    """The xBloom tools, for MCP clients and conversation agents."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass=hass, id=API_ID, name="xBloom Studio")
        self._entry = entry

    async def async_get_api_instance(self, llm_context: llm.LLMContext) -> llm.APIInstance:
        lab: CoffeeLab | None = self._entry.runtime_data.coffee_lab
        callbacks = self._entry.runtime_data.callbacks
        targets = tuple(sorted(callbacks.targets)) if callbacks is not None else ()
        tools: list[llm.Tool] = [XBloomTool(lab, targets)]
        if lab is not None:
            try:
                beans = await lab.store.async_list_beans()
            except STORE_UNREACHABLE as err:
                # The names are a hint. Without them the tools still work, the
                # machine's included, which needs no record of coffee.
                _LOGGER.warning("xbloom: the bags could not be read to name them: %s", err)
                beans = []
            tools.append(CoffeeLabTool(lab, tool_coffee_lab.describe(beans)))
        return llm.APIInstance(
            api=self, api_prompt=API_PROMPT, llm_context=llm_context, tools=tools,
        )


def async_register(hass: HomeAssistant, entry: ConfigEntry) -> Callable[[], None]:
    """Register the API; returns the call that removes it."""
    return llm.async_register_api(hass, XBloomAPI(hass, entry))
