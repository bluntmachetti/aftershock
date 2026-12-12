"""Town observation digest: render a Town Observation to a bounded string.

render_observation: deterministic compact text for small-context models, in Town's
vocabulary (pools, blocked districts, missions). The protocol sections and
``sanitize`` are domain-neutral and live in ``llm.render``; ``sanitize`` is
re-exported here for existing callers.
"""

from __future__ import annotations

from aftershock.kernel.protocol import Observation
from aftershock.llm.render import render_protocol_sections, sanitize

__all__ = ["render_observation", "sanitize"]


def render_observation(obs: Observation, max_missions: int = 12) -> str:
    """Render an Observation to a deterministic, bounded text string.

    Section order (per DESIGN.md):
    1. TICK / PANIC
    2. POOLS
    3. BLOCKED districts
    4. MISSIONS table (priority desc, deadline asc, id); capped at max_missions with (+N more)
    5. YOUR INBOX
    6. RULINGS
    7. RECENTLY REJECTED (last 3 ticks)  (prefixed "do not repeat these")
    8. ALLOWED DECISIONS
    """
    view = obs.view
    lines: list[str] = []

    # --- Section 1: TICK / PANIC ---
    tick = view.get("tick", obs.tick)
    panic = view.get("panic", 0.0)
    lines.append(f"TICK {tick}  PANIC {panic:.2f}")
    lines.append("")

    # --- Section 2: POOLS ---
    pool_avail: dict[str, int] = view.get("pool_availability", {})
    pool_parts = [f"{k}:{v}" for k, v in sorted(pool_avail.items())]
    lines.append("POOLS  " + "  ".join(pool_parts))
    lines.append("")

    # --- Section 3: BLOCKED ---
    blocked: list[str] = view.get("blocked_districts", [])
    if blocked:
        # Cap each district id and the total count to bound line length.
        blocked_parts = [d[:24] for d in blocked[:20]]
        lines.append("BLOCKED  " + " ".join(blocked_parts))
        lines.append("")

    # --- Section 4: MISSIONS table ---
    open_missions: list[dict] = view.get("open_missions", [])

    # Sort: priority desc, deadline_in asc, id asc
    def _mission_sort_key(m: dict) -> tuple[int, int, str]:
        return (-m.get("priority", 0), m.get("deadline_in", 9999), m.get("id", ""))

    sorted_missions = sorted(open_missions, key=_mission_sort_key)
    total_missions = len(sorted_missions)
    capped = sorted_missions[:max_missions]
    overflow = total_missions - len(capped)

    lines.append("MISSIONS")
    if capped:
        # Header
        lines.append(
            f"  {'id':<6} {'kind':<18} {'district':<22} {'sev':>3} {'lives':>5}"
            f" {'dl_in':>5} {'pri':>3} {'staffing'}"
        )
        for m in capped:
            mid = m.get("id", "")[:8]
            # Cap kind/district to column widths to bound digest size regardless of
            # individual field lengths (DESIGN.md:410 'bounded size regardless of world size').
            kind = m.get("kind", "")[:18]
            district = m.get("district", "")[:22]
            sev = m.get("severity", 0)
            lives = m.get("lives_at_risk", 0)
            dl_in = m.get("deadline_in", 0)
            pri = m.get("priority", 0)
            required: dict[str, int] = m.get("required", {})
            assigned: dict[str, int] = m.get("assigned", {})
            # staffing: "assigned/required" per resource kind, space-separated; cap res name
            staffing_parts = [
                f"{res[:16]}:{assigned.get(res, 0)}/{qty}"
                for res, qty in sorted(required.items())
            ]
            staffing = " ".join(staffing_parts)
            lines.append(
                f"  {mid:<6} {kind:<18} {district:<22} {sev:>3} {lives:>5}"
                f" {dl_in:>5} {pri:>3}  {staffing}"
            )
        if overflow > 0:
            lines.append(f"  (+{overflow} more)")
    else:
        lines.append("  (none)")
    lines.append("")

    # --- Sections 5-8: inbox, rulings, recent rejections, allowed decisions ---
    lines.extend(render_protocol_sections(obs))

    return "\n".join(lines)
