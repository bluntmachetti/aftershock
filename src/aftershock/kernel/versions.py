"""Version identifiers stamped into run manifests and derived reports.

A run produced before these markers existed carries none of them; readers treat
an absent marker as the legacy value so old run directories stay loadable.

``PROTOCOL_LEGACY`` is the routing the published 2026 studies ran under: an
unaddressed escalation fell through to the arbiter, any agent could answer a
bilateral proposal, and a bilateral outcome never reached its sender.
``PROTOCOL_CURRENT`` enforces typed addressing, binds each reply to its
proposal, recipient and lifetime, and returns exactly one outcome to the sender.

``TICK_ACCOUNTING_VERSION`` 1 reported ``ticks_run`` as ``last_tick + 1`` even
when the run stopped at its tick cap (one more than the ticks recorded);
version 2 counts completed steps.
"""

from __future__ import annotations

PROTOCOL_LEGACY = "society-protocol/1"
PROTOCOL_CURRENT = "society-protocol/2"

RUN_FORMAT_LEGACY = 1
RUN_FORMAT_VERSION = 2

TICK_ACCOUNTING_LEGACY = 1
TICK_ACCOUNTING_VERSION = 2
