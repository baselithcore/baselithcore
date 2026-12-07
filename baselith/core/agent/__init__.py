"""Typed developer-facing Agent API (see :mod:`baselith.core.agent.agent`)."""

from baselith.core.agent._handoff import (
    PROTECTED_HANDOFF,
    RAW_HANDOFF,
    STRICT_HANDOFF,
    HandoffPolicy,
)
from baselith.core.agent._repeat_guard import (
    AgentIterationLimitError,
    AgentLoopError,
    RepeatedToolCallError,
)
from baselith.core.agent.agent import Agent, AgentOutputValidationError, AgentResult
from baselith.core.agent.crew import (
    AgentUsage,
    CostFn,
    Crew,
    CrewResult,
    Task,
    TaskResult,
)
from baselith.core.agent.crew_hierarchical import ReviewDecision, ReviewVerdict
from baselith.core.agent.events import (
    AgentEvent,
    Completed,
    Failed,
    TextDelta,
    ToolCallFinished,
    ToolCallStarted,
)
from baselith.core.agent.group_chat import (
    CapabilitySelector,
    ChatMessage,
    GroupChat,
    GroupChatResult,
    LLMManagerSelector,
    Participant,
    RoundRobinSelector,
    SpeakerSelector,
)

__all__ = [
    "Agent",
    "AgentIterationLimitError",
    "AgentLoopError",
    "AgentEvent",
    "AgentOutputValidationError",
    "AgentResult",
    "AgentUsage",
    "CapabilitySelector",
    "ChatMessage",
    "Completed",
    "CostFn",
    "Crew",
    "CrewResult",
    "Failed",
    "GroupChat",
    "GroupChatResult",
    "HandoffPolicy",
    "LLMManagerSelector",
    "PROTECTED_HANDOFF",
    "Participant",
    "RAW_HANDOFF",
    "RepeatedToolCallError",
    "ReviewDecision",
    "ReviewVerdict",
    "RoundRobinSelector",
    "STRICT_HANDOFF",
    "SpeakerSelector",
    "Task",
    "TaskResult",
    "TextDelta",
    "ToolCallFinished",
    "ToolCallStarted",
]
