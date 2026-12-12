"""The only module that touches the OpenHands SDK (plan D2). Swap this file to change runner (e.g. OpenCode)."""

import json
import os
import sys
from dataclasses import dataclass

from pydantic import SecretStr

from openhands.sdk import LLM, Agent, Conversation, Message, TextContent, Tool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.event import ActionEvent, AgentErrorEvent, MessageEvent, ObservationEvent
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.terminal import TerminalTool

from . import activity, floor


def _text(content) -> str:
    return "".join(c.text for c in content if isinstance(c, TextContent))


def _feed(llm: LLM):
    """Forward agent events to the ticket's activity feed. Ticket is captured now, in the building thread."""
    ticket = activity.current()

    def on_event(event) -> None:
        if isinstance(event, ActionEvent):
            args = event.action.model_dump(exclude_none=True, exclude={"kind"}) if event.action else {}
            activity.emit("action", f"{event.tool_name} {json.dumps(args)}  [${llm.metrics.accumulated_cost:.4f}]",
                          ticket)
        elif isinstance(event, ObservationEvent):
            activity.emit("output", _text(event.observation.content), ticket)
        elif isinstance(event, AgentErrorEvent):
            activity.emit("error", event.error, ticket)
        elif isinstance(event, MessageEvent) and event.source == "agent":
            activity.emit("agent", _text(event.llm_message.content), ticket)

    return on_event


# Groq free tier: 8K tokens/min and ~200K tokens/day per model, so every request must stay under ~8K.
# OpenHands' default system prompt alone is ~3.3K tokens and history grows each turn; for groq/ models
# we swap in a short prompt, cap the history with a summarizer, cap output and wait out 429s.
GROQ_SYSTEM_PROMPT = """You are a coding agent working in the repository at {workdir}.
- Use the terminal and file_editor tools. file_editor paths must be absolute (start with {workdir}/).
- Save tokens: find code with grep/rg, read only the lines you need (sed -n or view_range),
  and pipe long command output through tail -n 40.
- Follow the patterns already in the repo. Make the smallest change that meets the task.
- Run the tests before you finish. When the task is done, call finish with a one-line summary."""
GROQ_SUMMARY_MODEL = "groq/openai/gpt-oss-20b"  # plain-text summaries only, and its own daily token bucket
GROQ_HISTORY_TOKENS = 4000  # + ~2K tool schemas + 1.5K output keeps each request under the 8K/min limit


PROVIDER_KEYS = {"openrouter/": "OPENROUTER_API_KEY", "nvidia_nim/": "NVIDIA_NIM_API_KEY", "groq/": "GROQ_API_KEY"}


def _llm(model: str, usage_id: str) -> LLM:
    """Each provider gets its own key; LLM_BASE_URL + LLM_API_KEY is the generic OpenAI-compatible endpoint
    (`openai/<model>`), so models from several providers can share one ladder."""
    named = next((env for prefix, env in PROVIDER_KEYS.items() if model.startswith(prefix)), None)
    key = os.environ.get(named) if named else os.environ.get("LLM_API_KEY")
    base_url = None if named else os.environ.get("LLM_BASE_URL") or None
    groq = model.startswith("groq/")
    extra = dict(
        # Groq rejects the prompt_cache_key param that the SDK sends by default.
        capability_overrides={"supports_prompt_cache_key": False},
        max_output_tokens=1500,
        # A 429 means the per-minute token window is full; it refills within 60s.
        num_retries=8, retry_min_wait=20, retry_max_wait=70,
    ) if groq else {}
    return LLM(
        usage_id=usage_id,
        model=model,
        api_key=SecretStr(key) if key else None,
        base_url=base_url,
        **extra,
    )


def fallbacks(model: str) -> list[str]:
    """The model, then ASSEMBLY_FALLBACK_MODELS in order: used when a provider is down or out of credit."""
    rest = [m.strip() for m in os.environ.get("ASSEMBLY_FALLBACK_MODELS", "").split(",") if m.strip()]
    return [model] + [m for m in rest if m != model]


GROQ_BAD_CALL_RETRIES = 3


def _groq_bad_tool_call(model: str, e: Exception) -> bool:
    return model.startswith("groq/") and "tool call validation failed" in str(e).lower()


def _agent_options(model: str, workdir: str) -> dict:
    if not model.startswith("groq/"):
        return {}
    return dict(system_prompt=GROQ_SYSTEM_PROMPT.format(workdir=os.path.abspath(workdir)),
                condenser=LLMSummarizingCondenser(llm=_llm(GROQ_SUMMARY_MODEL, "condenser"),
                                                  max_tokens=GROQ_HISTORY_TOKENS, max_size=40, keep_first=2))


def _count(model: str, llm: LLM) -> None:
    """Running per-model usage for Factory Floor and FACTORY.md."""
    u = llm.metrics.accumulated_token_usage
    floor.add_usage(model, u.prompt_tokens if u else 0, u.completion_tokens if u else 0, llm.metrics.accumulated_cost,
                    calls=max(1, len(llm.metrics.token_usages)))  # one entry per LLM response, not per agent run


def complete(model: str, prompt: str) -> str:
    """One-shot completion, used by the planner and the reviewer. A failing provider hands over to the next."""
    errors = []
    for m in fallbacks(model):
        llm = _llm(m, "oneshot")
        try:
            resp = llm.completion([Message(role="user", content=[TextContent(text=prompt)])])
            text = "".join(c.text for c in resp.message.content if isinstance(c, TextContent))
            if text.strip():
                return text
            errors.append(f"{m}: empty answer")
        except Exception as e:  # out of credit, down, timed out: try the next provider
            errors.append(f"{m}: {e}")
            activity.emit("error", f"{m} failed, trying the next model: {e}")
            print(f"model {m} failed, falling back: {e}", flush=True)
        finally:
            _count(m, llm)
    raise RuntimeError("every model failed:\n" + "\n".join(errors))


@dataclass
class WorkerResult:
    status: str  # finished | stuck | error | ... (OpenHands execution status)
    cost: float


WRAP_UP_STEPS = 10
WRAP_UP = ("You reached the step limit. Stop exploring. Run the gate command now; if it passes, commit any "
           "remaining work and call finish with a one-line summary. If it fails, make the smallest fix, then finish.")


def run_worker(workdir: str, task: str, model: str, max_iterations: int | None) -> WorkerResult:
    """One fresh-context worker pass. Success is decided by the caller's gate, never by this status.
    max_iterations None = unlimited steps; the SDK's stuck detector still ends a pass that loops."""
    llm = _llm(model, "worker")
    agent = Agent(llm=llm, tools=[Tool(name=TerminalTool.name), Tool(name=FileEditorTool.name)],
                  **_agent_options(model, workdir))
    hit_cap = []
    conv = Conversation(agent=agent, workspace=workdir, max_iteration_per_run=max_iterations or sys.maxsize,
                        stuck_detection=True,
                        callbacks=[_feed(llm), lambda e: getattr(e, "code", None) == "MaxIterationsReached"
                                   and hit_cap.append(True)])
    try:
        conv.send_message(task)
        for bad_calls in range(GROQ_BAD_CALL_RETRIES + 1):
            try:
                conv.run()
                break
            except Exception as e:
                # Groq validates tool calls server-side and fails the whole request on a malformed one;
                # tell the model and carry on instead of losing the attempt.
                if not (_groq_bad_tool_call(model, e) and bad_calls < GROQ_BAD_CALL_RETRIES):
                    raise
                conv.send_message(f"Your last tool call was rejected: {str(e)[-300:]}\n"
                                  "file_editor always needs `command` (view, create, str_replace, insert, undo_edit) "
                                  "and an absolute `path`. Continue the task.")
        if hit_cap:
            # The work is usually done by now; a short wrap-up in the same (prefix-cached) conversation is far
            # cheaper than a fresh pass that re-reads the whole repo.
            activity.emit("factory", f"Step limit reached; asking the worker to wrap up in {WRAP_UP_STEPS} steps")
            conv.max_iteration_per_run = WRAP_UP_STEPS
            conv.send_message(WRAP_UP)
            conv.run()
        status = conv.state.execution_status.value
    except Exception as e:  # a crashed pass is just a failed attempt; the escalation ladder moves on
        status = f"error: {e}"
    finally:
        conv.close()
        _count(model, llm)
    return WorkerResult(status=status, cost=llm.metrics.accumulated_cost)
