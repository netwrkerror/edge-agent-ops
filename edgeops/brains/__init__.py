"""Brains: anything with decide(view) -> named action.

Brains are swappable behind that one interface; the agent loop, the policy
gate, and the world never change when a brain is added or replaced.
"""

from __future__ import annotations

from edgeops.brains.mock import MockBrain

DEFAULT_MODEL = "qwen3:14b"


def build_brain(backend: str = "mock", model: str = DEFAULT_MODEL):
    """Construct the requested brain. The Ollama brain is imported lazily so
    the default mock path never touches the network-facing module."""
    if backend == "ollama":
        from edgeops.brains.ollama import OllamaBrain

        return OllamaBrain(model=model)
    return MockBrain()


__all__ = ["MockBrain", "build_brain", "DEFAULT_MODEL"]
