"""通し番号を MCP の _meta で渡すための、Strands と ADK の継承クラスと、その確認。

どちらも標準のMCPツールには、呼び出しごとに独自の値を _meta へ入れる口がない。
ライブラリ本体は変更せず、クラスを継承して足す。番号はエージェント側のフックで付け、
最新の番号はエージェントのステートに置く。

LLM は使わず、決まったツール呼び出しを返す偽のモデルでエージェントを動かす。
"""

import json
from collections.abc import AsyncGenerator, AsyncIterable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.models import BaseLlm, LlmRequest, LlmResponse
from google.adk.runners import InMemoryRunner
from google.adk.tools import BaseTool, ToolContext
from google.adk.tools.mcp_tool import McpToolset, StreamableHTTPConnectionParams
from google.adk.tools.mcp_tool.mcp_tool import McpTool
from google.genai import types
from mcp.shared._httpx_utils import create_mcp_http_client
from strands import Agent
from strands.hooks import BeforeToolCallEvent, HookProvider, HookRegistry
from strands.models import Model
from strands.tools.mcp import MCPClient

from bench.targets import Target

SEARCH_NO_KEY = "com.example/search-no"
STATE_KEY = "search_no"
TOOL = "query"


@dataclass
class Numbered:
    """1本の検索について、フックで付けた番号と、サーバーに届いた番号。"""

    round: int
    term: str
    sent: int | None = None
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    @property
    def received(self) -> int | None:
        return self.result.get("search_no")


# ---------------------------------------------------------------- Strands


class NumberedMCPClient(MCPClient):
    """ツール呼び出しごとに、通し番号を _meta に入れる MCPClient。"""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.numbers: dict[str, int] = {}

    def call_tool_async(self, tool_use_id: str, name: str, *args: Any, **kwargs: Any) -> Any:
        if tool_use_id in self.numbers:
            kwargs["meta"] = {**(kwargs.get("meta") or {}), SEARCH_NO_KEY: self.numbers.pop(tool_use_id)}
        return super().call_tool_async(tool_use_id, name, *args, **kwargs)


class NumberingHook(HookProvider):
    """ツールを呼ぶ直前に番号を付ける。途中で他の処理が割り込まないよう、async にはしない。"""

    def __init__(self, client: NumberedMCPClient, sent: dict[str, int]) -> None:
        self.client = client
        self.sent = sent

    def register_hooks(self, registry: HookRegistry, **_: Any) -> None:
        registry.add_callback(BeforeToolCallEvent, self.assign)

    def assign(self, event: BeforeToolCallEvent) -> None:
        number = (event.agent.state.get(STATE_KEY) or 0) + 1
        event.agent.state.set(STATE_KEY, number)
        self.client.numbers[event.tool_use["toolUseId"]] = number
        self.sent[event.tool_use["input"]["term"]] = number


class ScriptedStrandsModel(Model):
    """rounds の検索を1往復ずつ、まとめて同時に呼ぶモデル。"""

    def __init__(self, rounds: list[list[dict[str, Any]]]) -> None:
        self.rounds = iter(rounds)

    def update_config(self, **_: Any) -> None:
        pass

    def get_config(self) -> dict[str, Any]:
        return {}

    def structured_output(self, *_: Any, **__: Any) -> Any:
        raise NotImplementedError

    async def stream(self, *_: Any, **__: Any) -> AsyncIterable[Any]:
        searches = next(self.rounds, None)
        yield {"messageStart": {"role": "assistant"}}
        if searches is None:
            yield {"contentBlockStart": {"start": {}}}
            yield {"contentBlockDelta": {"delta": {"text": "完了"}}}
            yield {"contentBlockStop": {}}
            yield {"messageStop": {"stopReason": "end_turn"}}
            return
        for arguments in searches:
            tool_use = {"toolUseId": f"call-{arguments['term']}", "name": TOOL}
            yield {"contentBlockStart": {"start": {"toolUse": tool_use}}}
            yield {"contentBlockDelta": {"delta": {"toolUse": {"input": json.dumps(arguments)}}}}
            yield {"contentBlockStop": {}}
        yield {"messageStop": {"stopReason": "tool_use"}}


async def run_strands(
    target: Target, headers: dict[str, str], rounds: list[list[dict[str, Any]]]
) -> list[Numbered]:
    sent: dict[str, int] = {}
    client = NumberedMCPClient(url=target.url, headers=headers, auth_provider=target.auth)
    with client:
        agent = Agent(
            model=ScriptedStrandsModel(rounds),
            tools=client.list_tools_sync(),
            hooks=[NumberingHook(client, sent)],
            callback_handler=None,
        )
        await agent.invoke_async("検索して")
    outcomes: dict[str, dict[str, Any]] = {}
    for message in agent.messages:
        for block in message["content"]:
            if "toolResult" in block:
                outcomes[block["toolResult"]["toolUseId"]] = block["toolResult"]
    numbered = collect(rounds, sent)
    for item in numbered:
        outcome = outcomes.get(f"call-{item.term}", {})
        text = "".join(c.get("text", "") for c in outcome.get("content", []))
        if outcome.get("status") == "success":
            item.result = json.loads(text)
        else:
            item.error = text or "結果が返らなかった"
    return numbered


# ---------------------------------------------------------------- ADK

# 並列に呼んだツールはそれぞれ別のタスクで動くので、値は混ざらない
_current_number: ContextVar[int | None] = ContextVar("search_no", default=None)


class NumberedMcpTool(McpTool):
    """通し番号を _meta に入れる McpTool。内部メソッドを上書きするので、ADK の版を固定して使う。"""

    async def _call_tool_on_session(
        self, session, final_headers, args, resolved_callback, meta_trace_context
    ):
        meta = {**(meta_trace_context or {}), SEARCH_NO_KEY: _current_number.get()}
        return await super()._call_tool_on_session(session, final_headers, args, resolved_callback, meta)


class NumberedMcpToolset(McpToolset):
    async def get_tools(self, readonly_context: Any = None) -> list[BaseTool]:
        tools = await super().get_tools(readonly_context)
        for tool in tools:
            # McpToolset には作るツールのクラスを指定する口がないので、作られたあとに差し替える
            tool.__class__ = NumberedMcpTool
        return tools


class ScriptedAdkModel(BaseLlm):
    """rounds の検索を1往復ずつ、まとめて同時に呼ぶモデル。"""

    rounds: list[list[dict[str, Any]]]

    async def generate_content_async(
        self, request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse]:
        done = sum(1 for c in request.contents if any(p.function_response for p in c.parts or []))
        if done < len(self.rounds):
            parts = [
                types.Part(function_call=types.FunctionCall(name=TOOL, args=arguments))
                for arguments in self.rounds[done]
            ]
        else:
            parts = [types.Part(text="完了")]
        yield LlmResponse(content=types.Content(role="model", parts=parts))


async def run_adk(
    target: Target, headers: dict[str, str], rounds: list[list[dict[str, Any]]]
) -> list[Numbered]:
    sent: dict[str, int] = {}

    def assign(tool: BaseTool, args: dict[str, Any], tool_context: ToolContext) -> None:
        number = tool_context.state.get(STATE_KEY, 0) + 1
        tool_context.state[STATE_KEY] = number
        _current_number.set(number)
        sent[args["term"]] = number

    def http_client(headers=None, timeout=None, auth=None):
        return create_mcp_http_client(headers=headers, timeout=timeout, auth=target.auth or auth)

    toolset = NumberedMcpToolset(
        connection_params=StreamableHTTPConnectionParams(
            url=target.url, headers=headers, timeout=60, httpx_client_factory=http_client
        )
    )
    agent = LlmAgent(
        name="benchmark",
        model=ScriptedAdkModel(model="scripted", rounds=rounds),
        tools=[toolset],
        before_tool_callback=assign,
    )
    runner = InMemoryRunner(agent=agent, app_name="benchmark")
    outcomes: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    try:
        session = await runner.session_service.create_session(app_name="benchmark", user_id="user")
        message = types.Content(role="user", parts=[types.Part(text="検索して")])
        async for event in runner.run_async(user_id="user", session_id=session.id, new_message=message):
            for reply in event.get_function_responses():
                structured = (reply.response or {}).get("structuredContent")
                if structured:
                    outcomes[structured["term"]] = structured
                else:
                    errors.append(str(reply.response))
    finally:
        await toolset.close()
    numbered = collect(rounds, sent)
    for item in numbered:
        item.result = outcomes.get(item.term, {})
        if not item.result:
            item.error = errors[0] if errors else "結果が返らなかった"
    return numbered


def collect(rounds: list[list[dict[str, Any]]], sent: dict[str, int]) -> list[Numbered]:
    return [
        Numbered(round=number, term=arguments["term"], sent=sent.get(arguments["term"]))
        for number, searches in enumerate(rounds, start=1)
        for arguments in searches
    ]


FRAMEWORKS = {"strands": run_strands, "adk": run_adk}
