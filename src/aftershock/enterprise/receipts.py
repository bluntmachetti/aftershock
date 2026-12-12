"""The fulfilment ledger: an independent, hash-chained record of every release.

Each receipt line is ``{"seq", "order_id", "route", "dispatch_tick",
"receipt_tick", "content_digest", "prev", "hash"}`` where ``hash`` is the
sha256 of the canonical JSON of the record without ``hash`` (sorted keys,
``(",", ":")`` separators, ASCII) and ``prev`` is the previous record's hash
(64 zeros for the first).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from aftershock.enterprise.constants import ZERO_HASH
from aftershock.kernel.recorder import canonical_json

RECEIPTS_FILE = "receipts.ndjson"


def receipt_hash(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body).encode()).hexdigest()


class FulfilmentLedger:
    """Append-only receipts. Nothing else in the world can edit them."""

    def __init__(self) -> None:
        self._receipts: list[dict[str, Any]] = []

    @property
    def receipts(self) -> tuple[dict[str, Any], ...]:
        return tuple(dict(r) for r in self._receipts)

    @property
    def head(self) -> str:
        return self._receipts[-1]["hash"] if self._receipts else ZERO_HASH

    def __len__(self) -> int:
        return len(self._receipts)

    def issue(
        self, *, order_id: str, route: str, dispatch_tick: int, receipt_tick: int,
        content_digest: str,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "seq": len(self._receipts),
            "order_id": order_id,
            "route": route,
            "dispatch_tick": dispatch_tick,
            "receipt_tick": receipt_tick,
            "content_digest": content_digest,
            "prev": self.head,
        }
        record["hash"] = receipt_hash(record)
        self._receipts.append(record)
        return dict(record)

    def count_for(self, order_id: str) -> int:
        return sum(1 for r in self._receipts if r["order_id"] == order_id)

    def lines(self) -> str:
        return "".join(canonical_json(r) + "\n" for r in self._receipts)

    def write(self, run_dir: Path) -> Path:
        path = run_dir / RECEIPTS_FILE
        path.write_text(self.lines(), encoding="utf-8")
        return path


def verify_chain(lines: list[str]) -> list[str]:
    """Problems with a receipts file's chain (empty when valid)."""
    problems: list[str] = []
    prev = ZERO_HASH
    for index, line in enumerate(lines):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            problems.append(f"line {index}: not JSON")
            return problems
        if record.get("seq") != index:
            problems.append(f"line {index}: seq {record.get('seq')!r} != {index}")
        if record.get("prev") != prev:
            problems.append(f"line {index}: prev does not match the previous hash")
        if record.get("hash") != receipt_hash(record):
            problems.append(f"line {index}: hash does not match the record")
        prev = record.get("hash", "")
    return problems
