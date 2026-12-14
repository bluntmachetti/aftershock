"""Model-backed seats for the order-release domain.

Kept outside ``aftershock.enterprise`` so the domain itself never imports the
language-model layer. A seat built here goes through exactly the same kernel path,
validation and evidence as a scripted seat; only the controller differs.
"""

from aftershock.enterprise_llm.prompts import prompt_set_sha256
from aftershock.enterprise_llm.render import render_enterprise
from aftershock.enterprise_llm.seats import (
    controller_plan,
    intended_controllers,
    live_seats,
    recorded_seat_factory,
    resolve_role_models,
    seat_factory,
)

__all__ = [
    "controller_plan",
    "intended_controllers",
    "live_seats",
    "prompt_set_sha256",
    "recorded_seat_factory",
    "render_enterprise",
    "resolve_role_models",
    "seat_factory",
]
