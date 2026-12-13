from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

#生成一个带前缀的短随机 ID。
def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"

#定义消息的不同部分和消息结构。
class TextPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["text"] = "text"
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)

#推理部分，包含文本和元数据。
class ReasoningPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["reasoning"] = "reasoning"
    text: str
    metadata: dict[str, Any] = Field(default_factory=dict)

#StepStartPart 表示一次 assistant “处理步骤开始”的消息片段。
class StepStartPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["step-start"] = "step-start"
    snapshot: str | None = None

#StepFinishPart 表示一次 assistant “处理步骤结束”的消息片段，包含原因、消耗的 tokens 和时间等信息。
class StepFinishPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["step-finish"] = "step-finish"
    reason: str
    tokens: dict[str, Any] = Field(default_factory=dict)
    cost: float = 0.0
    latency_ms: int = 0
    snapshot: str | None = None

#CompactionPart 表示一次对之前消息内容进行“压缩”的消息片段，通常用于提示模型总结之前的对话内容以节省上下文长度。
class CompactionPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["compaction"] = "compaction"
    auto: bool
    overflow: bool = False

#ToolStatePending 表示“工具调用已经被识别出来，但还没有真正开始执行”的状态。
class ToolStatePending(BaseModel):
    status: Literal["pending"] = "pending"
    input: dict[str, Any] = Field(default_factory=dict)
    raw: str = ""

#ToolStateRunning 表示“工具调用正在执行中”的状态，包含输入、开始时间等信息。
class ToolStateRunning(BaseModel):
    status: Literal["running"] = "running"
    input: dict[str, Any] = Field(default_factory=dict)
    title: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default_factory=utc_now_iso)

#ToolStateCompleted 表示“工具调用已经完成”的状态，包含输入、输出、开始和结束时间等信息。
class ToolStateCompleted(BaseModel):
    status: Literal["completed"] = "completed"
    input: dict[str, Any] = Field(default_factory=dict)
    output: str
    title: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default_factory=utc_now_iso)
    completed_at: str = Field(default_factory=utc_now_iso)
    compacted_at: str | None = None

#ToolStateError 表示“工具调用执行失败”的状态，包含输入、错误信息、开始和结束时间等信息。
class ToolStateError(BaseModel):
    status: Literal["error"] = "error"
    input: dict[str, Any] = Field(default_factory=dict)
    error: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: str = Field(default_factory=utc_now_iso)
    completed_at: str = Field(default_factory=utc_now_iso)

#ToolPart 表示一次工具调用的消息片段，包含工具名称、调用 ID 和当前状态等信息。
class ToolPart(BaseModel):
    id: str = Field(default_factory=lambda: new_id("part"))
    type: Literal["tool"] = "tool"
    call_id: str
    tool: str
    state: ToolStatePending | ToolStateRunning | ToolStateCompleted | ToolStateError
    metadata: dict[str, Any] = Field(default_factory=dict)


Part = TextPart | ReasoningPart | StepStartPart | StepFinishPart | CompactionPart | ToolPart

#UserMessage 表示用户发送的消息，包含文本内容、使用的工具等信息。
class UserMessage(BaseModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    role: Literal["user"] = "user"
    created_at: str = Field(default_factory=utc_now_iso)
    agent_name: str
    model_name: str
    system: str | None = None
    tools: dict[str, bool] | None = None
    variant: str | None = None
    parts: list[Part] = Field(default_factory=list)
    summary: dict[str, Any] | None = None

#AssistantMessage 表示助手生成的消息，包含文本内容、使用的工具、消耗的 tokens 和时间等信息。
class AssistantMessage(BaseModel):
    id: str = Field(default_factory=lambda: new_id("msg"))
    role: Literal["assistant"] = "assistant"
    created_at: str = Field(default_factory=utc_now_iso)
    completed_at: str | None = None
    parent_id: str
    agent_name: str
    model_name: str
    path: dict[str, str] = Field(default_factory=dict)
    summary: bool = False
    cost: float = 0.0
    latency_ms: int = 0
    tokens: dict[str, Any] = Field(default_factory=dict)
    error: dict[str, Any] | None = None
    finish: str | None = None
    parts: list[Part] = Field(default_factory=list)


Message = UserMessage | AssistantMessage

#把项目内部的结构化消息对象，转换成通用的 chat
def message_to_chat_records(messages: list[Message]) -> list[dict[str, Any]]:
    # Non-destructive compaction anchor: if a CompactionPart exists in the
    # append-only message log, render strictly from the latest anchor onward.
    start_index = 0
    for idx, msg in enumerate(messages):
        if msg.role == "user" and any(isinstance(part, CompactionPart) for part in msg.parts):
            start_index = idx
    active_messages = messages[start_index:]

    records: list[dict[str, Any]] = []
    for message in active_messages:
        if message.role == "user":
            content = _collect_user_text(message)
            if not content.strip():
                continue
            records.append({"role": "user", "content": content})
            continue

        text = _collect_assistant_text(message)
        tool_parts = [part for part in message.parts if isinstance(part, ToolPart)]
        if tool_parts:
            records.append(
                {
                    "role": "assistant",
                    "content": text,
                    "tool_calls": [
                        {
                            "id": part.call_id,
                            "type": "function",
                            "function": {
                                "name": part.tool,
                                "arguments": json.dumps(part.state.input, ensure_ascii=False),
                            },
                        }
                        for part in tool_parts
                    ],
                }
            )
            for part in tool_parts:
                if isinstance(part.state, ToolStateCompleted):
                    if part.state.compacted_at is not None:
                        output_text = _format_pruned_tool_output(part)
                        pruned_meta = {**part.state.metadata, "pruned": True, "compacted_at": part.state.compacted_at}
                        payload = {
                            "tool": part.tool,
                            "ok": True,
                            "content": output_text,
                            "metadata": pruned_meta,
                        }
                    else:
                        payload = {
                            "tool": part.tool,
                            "ok": True,
                            "content": part.state.output,
                            "metadata": part.state.metadata,
                        }
                elif isinstance(part.state, ToolStateError):
                    payload = {
                        "tool": part.tool,
                        "ok": False,
                        "content": part.state.error,
                        "metadata": part.state.metadata,
                    }
                else:
                    continue
                records.append(
                    {
                        "role": "tool",
                        "tool_call_id": part.call_id,
                        "content": json.dumps(payload, ensure_ascii=False, indent=2),
                    }
                )
            continue

        if text.strip():
            records.append({"role": "assistant", "content": text})
    return records


def _format_pruned_tool_output(part: ToolPart) -> str:
    state = part.state
    assert isinstance(state, ToolStateCompleted)
    arg_preview = ", ".join(f"{k}={repr(v)[:80]}" for k, v in list(state.input.items())[:3])
    full_path = state.input.get("path") or state.metadata.get("full_output_path") or state.metadata.get("path")
    hint = f" Re-fetch via {full_path} if needed." if full_path else ""
    return f"[Pruned tool output: {part.tool}({arg_preview}), {len(state.output)} chars omitted to save context.{hint}]"

#从消息中提取纯文本内容，忽略其他类型的消息片段。
def _collect_user_text(message: UserMessage) -> str:
    chunks: list[str] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            chunks.append(part.text)
        elif isinstance(part, CompactionPart):
            chunks.append("What did we do so far?")
    return "\n".join(chunk for chunk in chunks if chunk.strip())

#从消息中提取纯文本内容，忽略其他类型的消息片段。
def _collect_assistant_text(message: AssistantMessage) -> str:
    chunks: list[str] = []
    for part in message.parts:
        if isinstance(part, TextPart):
            chunks.append(part.text)
        elif isinstance(part, ReasoningPart):
            chunks.append(part.text)
    return "\n".join(chunk for chunk in chunks if chunk.strip())
