"""The SBAR handoff: a draft of what the next shift needs to know about one patient."""

from enum import StrEnum


class HandoffMode(StrEnum):
    PACKED = "packed"  # code reads the chart with every tool and sends one prompt
    AGENT = "agent"  # the model chooses which tools to call
