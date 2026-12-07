from __future__ import annotations

from importlib import resources


def manager_instructions() -> str:
    """Return the packaged manager guide."""
    return (
        resources.files(__package__ or "agentrun")
        .joinpath("manager_instructions.md")
        .read_text(encoding="utf-8")
    )
