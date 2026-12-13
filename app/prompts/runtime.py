from __future__ import annotations

from app.config import PromptContext


def build_runtime_reminders(context: PromptContext) -> list[str]:
    reminders: list[str] = []
    evidence = context.evidence
    if context.mode_switched and context.previous_mode == "plan" and context.session_mode == "build":
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Your operational mode has changed from plan to build.",
                    "You are no longer in read-only mode, but editing is still gated by structured evidence.",
                    "Follow the staged workflow localize -> propose_patch -> apply_patch -> validate -> done.",
                    "You must locate files and symbols, form a root cause, and record a patch plan before writing.",
                    "</system-reminder>",
                ]
            )
        )
    elif context.mode_switched and context.previous_mode == "build" and context.session_mode == "plan":
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Your operational mode has changed from build to plan.",
                    "You are now in read-only mode.",
                    "Do not make edits, apply patches, or run shell commands that change system state.",
                    "</system-reminder>",
                ]
            )
        )

    if context.session_mode == "plan":
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Plan mode is active.",
                    "Do not make file edits, apply patches, or run shell commands that change system state.",
                    "Only inspect, analyze, and prepare a plan until the mode changes to build.",
                    "</system-reminder>",
                ]
            )
        )
    elif context.enable_evidence_gating:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Build mode is active.",
                    "You may inspect files, update evidence, and only edit when the evidence state allows it.",
                    "Blocked write attempts do not end the run; gather the missing evidence and continue.",
                    "</system-reminder>",
                ]
            )
        )
    else:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Build mode is active.",
                    "Inspect relevant files, apply minimal targeted edits directly, and verify your changes.",
                    "</system-reminder>",
                ]
            )
        )
    if context.enable_evidence_gating:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    f"Evidence phase: {evidence.phase}",
                    f"Candidate files: {', '.join(evidence.candidate_files) or 'none'}",
                    f"Candidate symbols: {', '.join(evidence.candidate_symbols) or 'none'}",
                    f"Root cause: {evidence.root_cause or 'none'}",
                    f"Confidence: {evidence.confidence:.2f}",
                    f"Verification plan: {', '.join(evidence.verification_plan) or 'none'}",
                    f"Patch plan: {evidence.patch_plan or 'none'}",
                    f"Modifications applied: {'yes' if evidence.modifications_applied else 'no'}",
                    f"Validation complete: {'yes' if evidence.validation_complete else 'no'}",
                    f"Validation summary: {evidence.validation_summary or 'none'}",
                    "Before editing code, first locate specific files, identify at least one concrete symbol, record a root-cause hypothesis, and describe how you will verify the fix.",
                    "During propose_patch, patch_plan is mandatory. During apply_patch, only apply a previously previewed patch. After the first successful modification, you must validate before the session can finish.",
                    "Treat root_cause as a revisable hypothesis: if inspection contradicts it, revise root_cause and patch_plan via update_evidence rather than committing to a no-op refactor.",
                    "If any of that evidence is missing, keep gathering evidence instead of editing.",
                    "</system-reminder>",
                ]
            )
        )
    if context.mode_switched and context.previous_mode is None:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    f"The session mode has just switched to {context.session_mode}.",
                    "Update your behavior immediately to match this mode.",
                    "</system-reminder>",
                ]
            )
        )
    if context.max_steps_reached:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "CRITICAL: Maximum steps reached for this run.",
                    "Do not make any tool calls.",
                    "Respond with text only, summarizing work completed, remaining work, and the next recommended action.",
                    "</system-reminder>",
                ]
            )
        )
    if context.tool_repeat_warning:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "Repeated tool-call pattern detected.",
                    context.tool_repeat_warning,
                    "Do not blindly repeat the same tool call. Either inspect a different source, change the arguments, or explain why another retry is necessary.",
                    "</system-reminder>",
                ]
            )
        )
    if context.blocked_reason:
        reminders.append(
            "\n".join(
                [
                    "<system-reminder>",
                    "The previous iteration was blocked.",
                    context.blocked_reason,
                    "If you continue, adapt your plan instead of retrying the same blocked action.",
                    "</system-reminder>",
                ]
            )
        )
    return reminders
