"""Phase 3 runtime agents: scouts + ranker, durable queue runner, scheduler.

The runner is intentionally not imported here: ``python -m app.agents.runner``
imports this package first, and importing runner in ``__init__`` would load it
before runpy executes it and trigger a RuntimeWarning. Import runner symbols
directly from ``app.agents.runner``.
"""

from app.agents.common import AgentDependencies, TaskOutcome, process_next_task
from app.agents.ranker import handle_ranker_task
from app.agents.scout import handle_scout_task

__all__ = [
    "AgentDependencies",
    "TaskOutcome",
    "handle_ranker_task",
    "handle_scout_task",
    "process_next_task",
]
