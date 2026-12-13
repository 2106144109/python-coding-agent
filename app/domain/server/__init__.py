from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import uuid
from contextlib import asynccontextmanager

from fastapi.responses import StreamingResponse
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect

from app.agent import CodingAgent
from app.api_models import (
    AbortSessionResponse,
    ForkSessionRequest,
    ForkSessionResponse,
    InstanceResponse,
    MCPItemsResponse,
    MCPStatusListResponse,
    MCPStatusResponse,
    PluginItemsResponse,
    PluginStatusListResponse,
    PluginStatusResponse,
    PtyResizeRequest,
    PtyCreateRequest,
    PtyDeleteResponse,
    PtyListResponse,
    PtySnapshotResponse,
    PtyResponse,
    PtyUpdateRequest,
    PtyWriteRequest,
    ProjectResponse,
    QuestionListResponse,
    QuestionReplyRequest,
    QuestionResponse,
    ResetSessionResponse,
    ResumeSessionRequest,
    RetrySessionRequest,
    RunRequest,
    RunResponse,
    SessionListResponse,
    SessionMessagesResponse,
    SessionRecordResponse,
    SessionStatusResponse,
    TaskListResponse,
    TaskResponse,
    TodoResponse,
    TUICommandRequest,
    TUICommandResponse,
    WorktreeCreateRequest,
    WorktreeDeleteResponse,
    WorktreeListResponse,
    WorktreeResponse,
)
from app.config import AgentConfig
from app.domain.instance import build_instance_runtime
from app.mcp_client import MCPError
from app.version import __version__


def create_app(config: AgentConfig) -> FastAPI:
    runtime = build_instance_runtime(config)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.instance_runtime = runtime
        try:
            yield
        finally:
            runtime.close()

    app = FastAPI(title="Coding Agent API", version=__version__, lifespan=lifespan)
    instance = runtime.info
    events = runtime.events
    pty = runtime.pty
    questions = runtime.questions
    todos = runtime.todos
    tasks = runtime.tasks
    project = runtime.project
    worktrees = runtime.worktrees
    mcp = runtime.mcp
    plugins = runtime.plugins

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/instance", response_model=InstanceResponse)
    def get_instance() -> InstanceResponse:
        return InstanceResponse(instance=instance)

    @app.get("/project", response_model=ProjectResponse)
    def get_project() -> ProjectResponse:
        return ProjectResponse(project=project)

    @app.get("/events")
    def stream_events(last_event_id: int = 0) -> StreamingResponse:
        return StreamingResponse(events.stream(after_id=last_event_id), media_type="text/event-stream")

    @app.post("/tui/commands", response_model=TUICommandResponse)
    def send_tui_command(request: TUICommandRequest) -> TUICommandResponse:
        event = events.publish("tui.command", command=request.command, payload=request.payload)
        return TUICommandResponse(accepted=True, event_id=event.id)

    @app.get("/worktrees", response_model=WorktreeListResponse)
    def list_worktrees() -> WorktreeListResponse:
        return WorktreeListResponse(worktrees=worktrees.list())

    @app.post("/worktrees", response_model=WorktreeResponse)
    def create_worktree(request: WorktreeCreateRequest) -> WorktreeResponse:
        try:
            info = worktrees.create(request.name, bootstrap_command=request.bootstrap_command)
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        except subprocess.CalledProcessError as exc:
            raise HTTPException(status_code=500, detail=exc.stderr or str(exc))
        return WorktreeResponse(worktree=info)

    @app.post("/worktrees/{name}/reset", response_model=WorktreeResponse)
    def reset_worktree(name: str, request: WorktreeCreateRequest | None = None) -> WorktreeResponse:
        try:
            info = worktrees.reset(name, bootstrap_command=request.bootstrap_command if request else None)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except subprocess.CalledProcessError as exc:
            raise HTTPException(status_code=500, detail=exc.stderr or str(exc))
        return WorktreeResponse(worktree=info)

    @app.delete("/worktrees/{name}", response_model=WorktreeDeleteResponse)
    def delete_worktree(name: str) -> WorktreeDeleteResponse:
        try:
            removed = worktrees.remove(name)
        except subprocess.CalledProcessError as exc:
            raise HTTPException(status_code=500, detail=exc.stderr or str(exc))
        return WorktreeDeleteResponse(removed=removed)

    @app.get("/mcp", response_model=MCPStatusListResponse)
    def list_mcp_servers() -> MCPStatusListResponse:
        return MCPStatusListResponse(servers=mcp.list_status())

    @app.post("/mcp/{name}/connect", response_model=MCPStatusResponse)
    def connect_mcp_server(name: str) -> MCPStatusResponse:
        try:
            return MCPStatusResponse(server=mcp.connect(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")

    @app.post("/mcp/{name}/disconnect", response_model=MCPStatusResponse)
    def disconnect_mcp_server(name: str) -> MCPStatusResponse:
        try:
            return MCPStatusResponse(server=mcp.disconnect(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")

    @app.post("/mcp/{name}/restart", response_model=MCPStatusResponse)
    def restart_mcp_server(name: str) -> MCPStatusResponse:
        try:
            return MCPStatusResponse(server=mcp.restart(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")

    @app.get("/mcp/{name}/tools", response_model=MCPItemsResponse)
    def list_mcp_tools(name: str) -> MCPItemsResponse:
        try:
            return MCPItemsResponse(items=mcp.list_tools(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")
        except MCPError as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/mcp/{name}/prompts", response_model=MCPItemsResponse)
    def list_mcp_prompts(name: str) -> MCPItemsResponse:
        try:
            return MCPItemsResponse(items=mcp.list_prompts(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")
        except MCPError as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/mcp/{name}/resources", response_model=MCPItemsResponse)
    def list_mcp_resources(name: str) -> MCPItemsResponse:
        try:
            return MCPItemsResponse(items=mcp.list_resources(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown MCP server: {name}")
        except MCPError as exc:
            raise HTTPException(status_code=500, detail=str(exc))

    @app.get("/plugins", response_model=PluginStatusListResponse)
    def list_plugins() -> PluginStatusListResponse:
        return PluginStatusListResponse(plugins=plugins.list_status())

    @app.post("/plugins/{name}/load", response_model=PluginStatusResponse)
    def load_plugin(name: str) -> PluginStatusResponse:
        try:
            info = plugins.load(name)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {name}")
        events.publish("plugin.loaded", plugin=info.model_dump())
        return PluginStatusResponse(plugin=info)

    @app.post("/plugins/{name}/unload", response_model=PluginStatusResponse)
    def unload_plugin(name: str) -> PluginStatusResponse:
        try:
            info = plugins.unload(name)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {name}")
        events.publish("plugin.unloaded", plugin=info.model_dump())
        return PluginStatusResponse(plugin=info)

    @app.post("/plugins/{name}/reload", response_model=PluginStatusResponse)
    def reload_plugin(name: str) -> PluginStatusResponse:
        try:
            info = plugins.reload(name)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {name}")
        events.publish("plugin.reloaded", plugin=info.model_dump())
        return PluginStatusResponse(plugin=info)

    @app.get("/plugins/{name}/tools", response_model=PluginItemsResponse)
    def list_plugin_tools(name: str) -> PluginItemsResponse:
        try:
            return PluginItemsResponse(items=plugins.list_tools(name))
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown plugin: {name}")

    @app.get("/pty", response_model=PtyListResponse)
    def list_pty_sessions() -> PtyListResponse:
        return PtyListResponse(sessions=pty.list())

    @app.post("/pty", response_model=PtyResponse)
    def create_pty_session(request: PtyCreateRequest) -> PtyResponse:
        info = pty.create(
            command=request.command,
            cwd=request.cwd or instance.directory,
            title=request.title,
            cols=request.cols,
            rows=request.rows,
        )
        return PtyResponse(pty=info)

    @app.get("/pty/{pty_id}", response_model=PtyResponse)
    def get_pty_session(pty_id: str) -> PtyResponse:
        info = pty.get(pty_id)
        if info is None:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")
        return PtyResponse(pty=info)

    @app.put("/pty/{pty_id}", response_model=PtyResponse)
    def update_pty_session(pty_id: str, request: PtyUpdateRequest) -> PtyResponse:
        try:
            info = pty.update(pty_id, title=request.title, cols=request.cols, rows=request.rows)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")
        return PtyResponse(pty=info)

    @app.get("/pty/{pty_id}/snapshot", response_model=PtySnapshotResponse)
    def snapshot_pty_session(pty_id: str, cursor: int = 0) -> PtySnapshotResponse:
        try:
            result = pty.snapshot(pty_id, cursor=cursor)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")
        return PtySnapshotResponse(snapshot=result)

    @app.get("/pty/{pty_id}/read", response_model=PtySnapshotResponse)
    def read_pty_session(pty_id: str, cursor: int = 0) -> PtySnapshotResponse:
        return snapshot_pty_session(pty_id, cursor=cursor)

    @app.get("/pty/{pty_id}/connect")
    def connect_pty_session(pty_id: str, cursor: int = 0) -> StreamingResponse:
        if pty.get(pty_id) is None:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")

        def stream():
            for item in pty.connect(pty_id, cursor=cursor):
                yield f"event: {item['type']}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.websocket("/pty/{pty_id}/connect")
    async def websocket_connect_pty_session(websocket: WebSocket, pty_id: str, cursor: int = 0) -> None:
        if pty.get(pty_id) is None:
            await websocket.close(code=4404, reason="Unknown PTY session")
            return
        await websocket.accept()
        stream = pty.connect(pty_id, cursor=cursor)

        def next_event():
            try:
                return next(stream)
            except StopIteration:
                return None

        async def send_loop() -> None:
            while True:
                item = await asyncio.to_thread(next_event)
                if item is None:
                    break
                await websocket.send_text(json.dumps(item, ensure_ascii=False))
                if item["type"] in {"pty.exited", "pty.deleted"}:
                    break

        async def receive_loop() -> None:
            while True:
                text = await websocket.receive_text()
                try:
                    frame = json.loads(text)
                except json.JSONDecodeError:
                    await websocket.send_text(json.dumps({"type": "pty.error", "payload": {"message": "invalid json"}}, ensure_ascii=False))
                    continue
                if not isinstance(frame, dict):
                    await websocket.send_text(json.dumps({"type": "pty.error", "payload": {"message": "frame must be an object"}}, ensure_ascii=False))
                    continue
                reply = pty.handle_connect_frame(pty_id, frame)
                if reply is not None:
                    await websocket.send_text(json.dumps(reply.model_dump(), ensure_ascii=False))
                    if reply.type == "pty.close":
                        break

        sender = asyncio.create_task(send_loop())
        receiver = asyncio.create_task(receive_loop())
        try:
            done, pending = await asyncio.wait({sender, receiver}, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
        finally:
            stream.close()
            with contextlib.suppress(Exception):
                await websocket.close()

    @app.get("/pty/{pty_id}/attach")
    def attach_pty_session(pty_id: str, cursor: int = 0) -> StreamingResponse:
        return connect_pty_session(pty_id, cursor=cursor)

    @app.post("/pty/{pty_id}/write", response_model=PtyResponse)
    def write_pty_session(pty_id: str, request: PtyWriteRequest) -> PtyResponse:
        try:
            info = pty.write(pty_id, request.data, append_newline=request.append_newline)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        return PtyResponse(pty=info)

    @app.post("/pty/{pty_id}/resize", response_model=PtyResponse)
    def resize_pty_session(pty_id: str, request: PtyResizeRequest) -> PtyResponse:
        return update_pty_session(pty_id, PtyUpdateRequest(cols=request.cols, rows=request.rows))

    @app.post("/pty/{pty_id}/interrupt", response_model=PtyResponse)
    def interrupt_pty_session(pty_id: str) -> PtyResponse:
        try:
            info = pty.interrupt(pty_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown PTY session: {pty_id}")
        return PtyResponse(pty=info)

    @app.delete("/pty/{pty_id}", response_model=PtyDeleteResponse)
    def delete_pty_session(pty_id: str) -> PtyDeleteResponse:
        return PtyDeleteResponse(removed=pty.remove(pty_id))

    @app.get("/sessions", response_model=SessionListResponse)
    def list_sessions() -> SessionListResponse:
        agent = CodingAgent(config)
        return SessionListResponse(sessions=agent.sessions.list_sessions())

    @app.get("/tasks", response_model=TaskListResponse)
    def list_tasks(session_id: str | None = None) -> TaskListResponse:
        return TaskListResponse(tasks=tasks.list(parent_session_id=session_id))

    @app.get("/tasks/{task_id}", response_model=TaskResponse)
    def get_task(task_id: str) -> TaskResponse:
        task = tasks.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"Unknown task: {task_id}")
        return TaskResponse(task=task)

    @app.get("/sessions/status", response_model=SessionStatusResponse)
    def list_session_status() -> SessionStatusResponse:
        return SessionStatusResponse(statuses=events.list_session_status())

    @app.get("/questions", response_model=QuestionListResponse)
    def list_questions(session_id: str | None = None, status: str | None = "pending") -> QuestionListResponse:
        return QuestionListResponse(questions=questions.list(session_id=session_id, status=status))

    @app.post("/questions/{request_id}/reply", response_model=QuestionResponse)
    def reply_question(request_id: str, request: QuestionReplyRequest) -> QuestionResponse:
        try:
            result = questions.reply(request_id, request.answer)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown question request: {request_id}")
        events.publish("question.replied", request_id=request_id, session_id=result.request.session_id, answer=request.answer)
        return QuestionResponse(question=result.request)

    @app.post("/questions/{request_id}/reject", response_model=QuestionResponse)
    def reject_question(request_id: str) -> QuestionResponse:
        try:
            result = questions.reject(request_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown question request: {request_id}")
        events.publish("question.rejected", request_id=request_id, session_id=result.request.session_id)
        return QuestionResponse(question=result.request)

    @app.get("/sessions/{session_id}", response_model=SessionRecordResponse)
    def get_session(session_id: str) -> SessionRecordResponse:
        agent = CodingAgent(config)
        record = agent.sessions.load_record(session_id)
        if not record.messages and record.info.title.startswith("New session - "):
            raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
        return SessionRecordResponse(session=record)

    @app.get("/sessions/{session_id}/messages", response_model=SessionMessagesResponse)
    def list_session_messages(
        session_id: str,
        limit: int = 20,
        before: str | None = None,
        after: str | None = None,
    ) -> SessionMessagesResponse:
        agent = CodingAgent(config)
        try:
            page = agent.sessions.list_message_page(session_id, limit=limit, before=before, after=after)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
        return SessionMessagesResponse(page=page)

    @app.post("/sessions/{session_id}/fork", response_model=ForkSessionResponse)
    def fork_session(session_id: str, request: ForkSessionRequest) -> ForkSessionResponse:
        agent = CodingAgent(config)
        target_session_id = request.session_id or f"{session_id}-fork-{uuid.uuid4().hex[:6]}"
        try:
            record = agent.fork_session(
                session_id,
                target_session_id,
                title=request.title,
                include_messages=request.include_messages,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
        except FileExistsError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        events.publish("session.forked", session_id=session_id, target_session_id=target_session_id)
        return ForkSessionResponse(session=record)

    @app.post("/sessions/{session_id}/reset", response_model=ResetSessionResponse)
    def reset_session(session_id: str) -> ResetSessionResponse:
        agent = CodingAgent(config)
        agent.clear_session(session_id)
        events.set_session_status(session_id, "idle", detail="reset")
        events.publish("session.reset", session_id=session_id)
        return ResetSessionResponse(session_id=session_id, cleared=True)

    @app.post("/sessions/{session_id}/abort", response_model=AbortSessionResponse)
    def abort_session(session_id: str) -> AbortSessionResponse:
        agent = CodingAgent(config)
        try:
            agent.request_abort(session_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
        events.publish("session.abort.requested", session_id=session_id)
        return AbortSessionResponse(session_id=session_id, abort_requested=True)

    @app.post("/runs", response_model=RunResponse)
    def run_once(request: RunRequest) -> RunResponse:
        agent = CodingAgent(config, confirm_policy=request.confirm_policy, session_mode=request.mode)
        if request.reset_session:
            agent.clear_session(request.session_id)
        result = agent.run(request.prompt, session_id=request.session_id, stream=request.stream)
        return RunResponse(session_id=request.session_id, result=result, info=agent.get_session_info(request.session_id))

    @app.post("/sessions/{session_id}/continue", response_model=RunResponse)
    def continue_session(session_id: str, request: RunRequest) -> RunResponse:
        agent = CodingAgent(config, confirm_policy=request.confirm_policy, session_mode=request.mode)
        result = agent.run(request.prompt, session_id=session_id, stream=request.stream)
        return RunResponse(session_id=session_id, result=result, info=agent.get_session_info(session_id))

    @app.post("/sessions/{session_id}/resume", response_model=RunResponse)
    def resume_session(session_id: str, request: ResumeSessionRequest) -> RunResponse:
        agent = CodingAgent(config, confirm_policy=request.confirm_policy, session_mode=request.mode)
        result = agent.run(request.user_input, session_id=session_id, stream=request.stream)
        return RunResponse(session_id=session_id, result=result, info=agent.get_session_info(session_id))

    @app.post("/sessions/{session_id}/retry", response_model=RunResponse)
    def retry_session(session_id: str, request: RetrySessionRequest) -> RunResponse:
        agent = CodingAgent(config, confirm_policy=request.confirm_policy, session_mode=request.mode)
        try:
            retry_prompt = agent.prepare_retry(session_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=f"Unknown session: {session_id}")
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        result = agent.run(retry_prompt, session_id=session_id, stream=request.stream)
        events.publish("session.retry", session_id=session_id)
        return RunResponse(session_id=session_id, result=result, info=agent.get_session_info(session_id))

    @app.post("/sessions/{session_id}/answer", response_model=RunResponse)
    def answer_session(session_id: str, request: ResumeSessionRequest) -> RunResponse:
        pending = questions.latest_pending_for_session(session_id)
        if pending is not None:
            try:
                questions.reply(pending.id, request.user_input)
            except KeyError:
                pass
        agent = CodingAgent(config, confirm_policy=request.confirm_policy, session_mode=request.mode)
        result = agent.run(request.user_input, session_id=session_id, stream=request.stream)
        return RunResponse(session_id=session_id, result=result, info=agent.get_session_info(session_id))

    @app.get("/sessions/{session_id}/todo", response_model=TodoResponse)
    def get_session_todo(session_id: str) -> TodoResponse:
        return TodoResponse(todo=todos.get(session_id))

    return app
