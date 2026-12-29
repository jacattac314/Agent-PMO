"""Canonical Hermes agent adapters layer."""

from hermes.adapters.base import AdapterResult, build_agent_argv, detect_available_agents, run_confined_subprocess

__all__ = [
    "AdapterResult",
    "build_agent_argv",
    "detect_available_agents",
    "run_confined_subprocess",
]
