#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Production agent gateway for the project lifecycle.

The transport is the existing ClaudeCodeSubAgentAdapter. This module adds no
simulated success: a missing adapter, transport exception, timeout or failed
call remains a failed AgentCallResult. The only interpretation added here is
the explicit trailing JSON needs_info protocol from architecture §7.4.
"""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from engineering.contracts import AgentCallResult, utc_now


_FENCE_RE = re.compile(
    r"```(?:json)?\s*\n?(\{.*?\})\s*```\s*$",
    re.IGNORECASE | re.DOTALL,
)


def parse_needs_info_output(output: str) -> Dict[str, Any]:
    """Parse only an explicit JSON object/fence at the end of agent output.

    Ordinary prose such as "I need more information" is deliberately ignored.
    Invalid trailing JSON is not treated as needs_info; callers that require
    structured output will reject it as a protocol failure instead.
    """
    text = str(output or "").strip()
    if not text:
        return {}
    candidates: List[str] = []
    if text.startswith("{") and text.endswith("}"):
        candidates.append(text)
    match = _FENCE_RE.search(text)
    if match:
        candidates.append(match.group(1))
    for candidate in reversed(candidates):
        try:
            data = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(data, Mapping):
            return dict(data)
    return {}


def _question_text(value: Any) -> List[str]:
    if value is None:
        return []
    raw_items = value if isinstance(value, (list, tuple)) else [value]
    questions: List[str] = []
    for item in raw_items:
        if isinstance(item, Mapping):
            text = item.get("question") or item.get("text") or item.get("id") or ""
            question_id = str(item.get("question_id") or item.get("id") or "").strip()
            if question_id and text and str(text) != question_id:
                text = "%s: %s" % (question_id, text)
        else:
            text = item
        if str(text or "").strip():
            questions.append(str(text).strip())
    return questions


class ClaudeCodeGateway:
    """Normalize existing adapter results into engineering AgentCallResult."""

    def __init__(self, project_root: Optional[Path] = None, adapter: Any = None) -> None:
        self.project_root = Path(project_root or Path.cwd()).expanduser().resolve()
        self._adapter = adapter

    @property
    def adapter(self) -> Any:
        if self._adapter is None:
            # Import lazily so tests and non-Claude hosts can inject a transport
            # without paying import cost or selecting a bridge prematurely.
            from claude_code_subagent_adapter import ClaudeCodeSubAgentAdapter

            self._adapter = ClaudeCodeSubAgentAdapter()
        return self._adapter

    def invoke(
        self,
        agent_type: str,
        task: str,
        context: Optional[Mapping[str, Any]] = None,
    ) -> AgentCallResult:
        started = utc_now()
        started_clock = time.monotonic()
        call_context = dict(context or {})
        call_context.setdefault("project_root", str(self.project_root))
        try:
            raw = self.adapter.invoke_agent(agent_type, task, call_context)
            result = AgentCallResult.from_adapter(raw)
        except Exception as exc:
            result = AgentCallResult(
                success=False,
                error="%s: %s" % (type(exc).__name__, exc),
                status="error",
                metadata={"agent_type": agent_type, "gateway": "claude_code"},
            )
        result.started_at = result.started_at or started
        result.ended_at = result.ended_at or utc_now()
        if not result.duration_sec:
            result.duration_sec = round(time.monotonic() - started_clock, 3)
        result.metadata.setdefault("agent_type", agent_type)
        result.metadata.setdefault("gateway", "claude_code")

        structured = parse_needs_info_output(result.output)
        status = str(structured.get("status") or "").strip().lower()
        questions = _question_text(
            structured.get("questions") or structured.get("needs_info")
        )
        if status in ("needs_info", "waiting_for_user", "need_info") and questions:
            result.questions = list(dict.fromkeys(result.questions + questions))
            result.status = "needs_info"
            # A transport call can succeed while the agent explicitly asks a
            # blocking question. This is not stage success.
            result.metadata["structured_status"] = status
            result.metadata["needs_info_payload"] = structured
        elif result.status in ("needs_info", "waiting_for_user") and not result.questions:
            result.questions = ["Agent 返回 %s，但未提供具体问题" % result.status]
        return result


__all__ = ["ClaudeCodeGateway", "parse_needs_info_output"]
