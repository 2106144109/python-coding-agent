from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from app.agent import CodingAgent
from app.config import AgentConfig, ConfigError
from app.domain.provider import format_llm_error
from app.domain.session import SessionInfo
from app.version import __version__


#解析命令行参数，并决定启动 coding agent 的哪种模式
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Minimal Python coding agent")
    parser.add_argument("--config", help="Path to coding-agent.json", default=None)
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="Run the coding agent")
    _add_run_arguments(run_parser)

    chat_parser = subparsers.add_parser("chat", help="Start an interactive persistent chat session")
    _add_chat_arguments(chat_parser)

    tui_parser = subparsers.add_parser("tui", help="Start the terminal UI client")
    tui_parser.add_argument("--session", default="default", help="Default session identifier")
    tui_parser.add_argument("--api-url", default="http://127.0.0.1:8000", help="Local service base URL")
    tui_parser.add_argument("--no-auto-start", action="store_true", help="Do not auto-start the local service if it is unavailable")

    serve_parser = subparsers.add_parser("serve", help="Start the local HTTP API")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8000)

    sessions_parser = subparsers.add_parser("sessions", help="List saved sessions")
    sessions_parser.add_argument("--json", action="store_true", help="Emit JSON output")

    inspect_parser = subparsers.add_parser("inspect-session", help="Print a saved session")
    inspect_parser.add_argument("session_id")
    inspect_parser.add_argument("--json", action="store_true", help="Emit JSON output")

    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] not in {"run", "chat", "tui", "serve", "sessions", "inspect-session"} and not argv[0].startswith("-"):
        argv = ["run", *argv]
    elif not argv:
        argv = ["run"]
    return parser.parse_args(argv)

#这个函数定义了 coding-agent run 可以怎么用，以及用户能控制哪些运行行为
def _add_run_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("prompt", nargs="?", default=None, help="User request for the agent")
    parser.add_argument("--task-file", default=None, help="Read the user prompt from a UTF-8 text file")
    parser.add_argument("--workdir", default=None, help="Override workspace directory")
    parser.add_argument("--session-dir", default=None, help="Override session storage directory")
    parser.add_argument("--docker-image", default=None, help="Override sandbox Docker image")
    parser.add_argument("--sandbox-backend", choices=["host", "docker"], default=None, help="Override sandbox backend")
    parser.add_argument("--session", default="default", help="Persistent session identifier")
    parser.add_argument("--mode", choices=["build", "plan"], default=None, help="Session operating mode override")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output")
    parser.add_argument("--no-stream", action="store_true", help="Disable streaming output")
    parser.add_argument("--no-usage-summary", action="store_true", help="Disable the terminal usage summary")
    parser.add_argument("--reset-session", action="store_true", help="Clear the target session before running")
    parser.add_argument("--confirm-policy", choices=["always", "never"], default=None, help="Editing confirmation behavior")

#_add_chat_arguments() 定义了交互式聊天模式的启动参数，让用户能控制会话、模式、输出方式、是否重置历史，以及文件修改确认策略。
def _add_chat_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--session", default="default", help="Persistent session identifier")
    parser.add_argument("--mode", choices=["build", "plan"], default=None, help="Session operating mode override")
    parser.add_argument("--no-stream", action="store_true", help="Disable streaming output")
    parser.add_argument("--no-usage-summary", action="store_true", help="Disable the terminal usage summary")
    parser.add_argument("--reset-session", action="store_true", help="Clear the target session before starting chat")
    parser.add_argument("--confirm-policy", choices=["always", "never"], default=None, help="Editing confirmation behavior")

#main() 是 CLI 的总调度函数。它不直接做 agent 推理，而是判断“用户想干什么”，然后把控制权交给 _serve()、_chat_loop()、_list_sessions()、_inspect_session() 或 _run_agent()。
def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    overrides: dict[str, object] = {}
    if getattr(args, "workdir", None):
        overrides["WORKSPACE_DIR"] = args.workdir
    if getattr(args, "session_dir", None):
        overrides["SESSION_DIR"] = args.session_dir
    try:
        config = AgentConfig.load(config_path=args.config, overrides=overrides or None)
    except ConfigError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(2) from exc
    if getattr(args, "sandbox_backend", None):
        config.sandbox.backend = args.sandbox_backend
    if getattr(args, "docker_image", None):
        config.sandbox.docker_image = str(args.docker_image)

    if args.command == "serve":
        _serve(config, host=args.host, port=args.port)
        return
    if args.command == "chat":
        _chat_loop(config, args)
        return
    if args.command == "tui":
        from app.domain.tui import run_tui

        raise SystemExit(run_tui(args.api_url, default_session=args.session, config_path=args.config, auto_start=not args.no_auto_start))
    if args.command == "sessions":
        _list_sessions(config, as_json=args.json)
        return
    if args.command == "inspect-session":
        _inspect_session(config, args.session_id, as_json=args.json)
        return
    _run_agent(config, args)

#_run_agent() 是执行单次 agent 任务的主流程，负责创建 agent、处理 session、运行 prompt、管理流式输出、错误处理、JSON 输出和 usage 摘要。
def _run_agent(config: AgentConfig, args: argparse.Namespace) -> None:
    def confirm_callback(preview: str) -> bool:
        print(preview)
        while True:
            answer = input("Apply change? [y/n]: ").strip().lower()
            if answer in {"y", "yes"}:
                return True
            if answer in {"n", "no"}:
                return False

    prompt_text = args.prompt
    if getattr(args, "task_file", None):
        task_path = Path(args.task_file)
        try:
            prompt_text = task_path.read_text(encoding="utf-8")
        except OSError as exc:
            print(f"Unable to read task file {task_path}: {exc}", file=sys.stderr)
            raise SystemExit(2) from exc
    if not prompt_text:
        print("Error: a prompt argument or --task-file is required.", file=sys.stderr)
        raise SystemExit(2)

    effective_confirm = (args.confirm_policy or config.confirm_policy or "always").strip().lower()
    interactive_confirm = confirm_callback if (effective_confirm != "never" and sys.stdin.isatty()) else None

    agent = CodingAgent(
        config,
        confirm_policy=args.confirm_policy,
        confirm_callback=interactive_confirm,
        session_mode=args.mode,
    )
    try:
        if args.reset_session:
            agent.clear_session(args.session)

        streamed = {"active": False}
        streamed_chunks: list[str] = []

        def on_text_delta(chunk: str) -> None:
            streamed["active"] = True
            streamed_chunks.append(chunk)
            print(chunk, end="", flush=True)

        try:
            result = agent.run(
                prompt_text,
                session_id=args.session,
                stream=not args.no_stream,
                on_text_delta=on_text_delta if not args.no_stream else None,
            )
        except Exception as exc:
            print(format_llm_error(exc, config), file=sys.stderr)
            raise SystemExit(1) from exc
        combined_stream = "".join(streamed_chunks).strip()
        if streamed["active"]:
            print(file=sys.stdout)
        if result and not args.json:
            if not combined_stream or result.strip() not in combined_stream:
                print(result)
        if args.json:
            info = agent.get_session_info(args.session)
            print(
                json.dumps(
                    {
                        "session_id": args.session,
                        "result": result,
                        "info": info.model_dump(),
                        "runtime_stats": agent.get_runtime_stats(),
                    },
                    indent=2,
                )
            )
            return
        if not args.no_usage_summary and config.usage_summary:
            _print_usage_summary(agent, args.session)
    finally:
        agent.tools.close()


def _print_usage_summary(agent: CodingAgent, session_id: str) -> None:
    info = agent.get_session_info(session_id)
    usage = info.usage
    if usage is None or usage.calls == 0:
        return
    models = ", ".join(usage.models) if usage.models else "unknown"
    providers = ", ".join(usage.providers) if usage.providers else "unknown"
    print(
        "\n".join(
            [
                "",
                f"[usage] calls={usage.calls} total_tokens={usage.total_tokens} input={usage.input_tokens} output={usage.output_tokens}",
                f"[usage] latency_ms={usage.latency_ms} estimated_cost_usd={usage.estimated_cost_usd:.8f}",
                f"[usage] models={models} providers={providers}",
            ]
        ),
        file=sys.stdout,
    )


def _list_sessions(config: AgentConfig, as_json: bool) -> None:
    agent = CodingAgent(config)
    sessions = agent.sessions.list_sessions()
    if as_json:
        print(json.dumps({"sessions": [item.model_dump() for item in sessions]}, indent=2))
        return
    for info in sessions:
        print(f"{info.id}\t{info.mode}\t{info.updated_at}")


def _inspect_session(config: AgentConfig, session_id: str, as_json: bool) -> None:
    agent = CodingAgent(config)
    record = agent.sessions.load_record(session_id)
    if as_json:
        print(record.model_dump_json(indent=2))
        return
    print(record.model_dump_json(indent=2))


def _serve(config: AgentConfig, host: str, port: int) -> None:
    import uvicorn
    from app.domain.server import create_app

    app = create_app(config)
    uvicorn.run(app, host=host, port=port)


def _chat_prompt_label(info: SessionInfo) -> str:
    return "answer> " if info.awaiting_input else "> "


def _chat_status_lines(info: SessionInfo) -> list[str]:
    lines = [f"[chat] mode={info.mode}", "[chat] Enter a message to continue. Commands: /help /exit /reset /mode /status"]
    if info.awaiting_input:
        lines.append(f"[chat] awaiting input: {info.pending_question or 'question requested'}")
    return lines


def _chat_loop(config: AgentConfig, args: argparse.Namespace) -> None:
    def confirm_callback(preview: str) -> bool:
        print(preview)
        while True:
            answer = input("Apply change? [y/n]: ").strip().lower()
            if answer in {"y", "yes"}:
                return True
            if answer in {"n", "no"}:
                return False

    effective_confirm = (args.confirm_policy or config.confirm_policy or "always").strip().lower()
    interactive_confirm = confirm_callback if (effective_confirm != "never" and sys.stdin.isatty()) else None

    agent = CodingAgent(
        config,
        confirm_policy=args.confirm_policy,
        confirm_callback=interactive_confirm,
        session_mode=args.mode,
    )
    if args.reset_session:
        agent.clear_session(args.session)

    print(f"[chat] session={args.session}")
    for line in _chat_status_lines(agent.get_session_info(args.session)):
        print(line)

    while True:
        try:
            prompt = input(_chat_prompt_label(agent.get_session_info(args.session))).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt:
            continue
        if prompt in {"/exit", "/quit"}:
            break
        if prompt == "/help":
            print("/help  显示帮助")
            print("/exit  退出 chat")
            print("/reset 清空当前 session")
            print("/mode  显示当前 session mode")
            print("/status 显示当前 session 状态")
            continue
        if prompt == "/reset":
            agent.clear_session(args.session)
            print(f"[chat] 已清空 session: {args.session}")
            continue
        if prompt == "/mode":
            info = agent.get_session_info(args.session)
            print(f"[chat] mode={info.mode}")
            continue
        if prompt == "/status":
            for line in _chat_status_lines(agent.get_session_info(args.session)):
                print(line)
            continue

        streamed = {"active": False}
        streamed_chunks: list[str] = []

        def on_text_delta(chunk: str) -> None:
            streamed["active"] = True
            streamed_chunks.append(chunk)
            print(chunk, end="", flush=True)

        try:
            result = agent.run(
                prompt,
                session_id=args.session,
                stream=not args.no_stream,
                on_text_delta=on_text_delta if not args.no_stream else None,
            )
        except Exception as exc:
            print(format_llm_error(exc, config), file=sys.stderr)
            continue

        combined_stream = "".join(streamed_chunks).strip()
        if streamed["active"]:
            print()
        if result:
            if not combined_stream or result.strip() not in combined_stream:
                print(result)
        info = agent.get_session_info(args.session)
        if info.awaiting_input and info.pending_question:
            print(f"[chat] pending question: {info.pending_question}")
        if not args.no_usage_summary and config.usage_summary:
            _print_usage_summary(agent, args.session)


if __name__ == "__main__":
    main()
