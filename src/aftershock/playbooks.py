"""Versioned playbooks and their lifecycle, independent of any domain.

A playbook is a small JSON document. Its identity is the SHA-256 of its
canonical JSON (sorted keys, ``(",", ":")`` separators), so two copies of the
same content are the same version. What the document must contain is the
domain's business: the registry takes an optional validation hook.

:class:`PlaybookRegistry` is an append-only log. Every change of status is a new
entry ``{seq, action, version_sha256, parent_sha256, status, by, evidence,
reason}``; nothing is edited in place. :meth:`PlaybookRegistry.verify_chain`
replays the log from the start and reports every inconsistency, so a log that
was edited after the fact (a status changed, an entry removed, a document
altered) is detected.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Callable
from typing import Any

DRAFT = "draft"
CANDIDATE = "candidate"
ACTIVE = "active"
SUPERSEDED = "superseded"
REJECTED = "rejected"
ROLLED_BACK = "rolled_back"
RETIRED = "retired"
STATUSES: tuple[str, ...] = (
    DRAFT, CANDIDATE, ACTIVE, SUPERSEDED, REJECTED, ROLLED_BACK, RETIRED,
)

# action -> (statuses it may start from, status it leaves). ``None`` = not yet in the log.
TRANSITIONS: dict[str, tuple[frozenset[str | None], str]] = {
    "create": (frozenset({None}), DRAFT),
    "propose": (frozenset({DRAFT}), CANDIDATE),
    "promote": (frozenset({CANDIDATE}), ACTIVE),
    # An operator override: puts a version in service whatever its gate said.
    "force_promote": (frozenset({CANDIDATE, REJECTED}), ACTIVE),
    "supersede": (frozenset({ACTIVE}), SUPERSEDED),  # written by promote / force_promote
    "reject": (frozenset({DRAFT, CANDIDATE}), REJECTED),
    "rollback": (frozenset({ACTIVE}), ROLLED_BACK),
    "restore": (frozenset({SUPERSEDED}), ACTIVE),  # written by rollback, for the parent
    "retire": (frozenset({DRAFT, CANDIDATE, SUPERSEDED, REJECTED, ROLLED_BACK}), RETIRED),
}
ENTRY_KEYS = ("seq", "action", "version_sha256", "parent_sha256", "status", "by", "evidence",
              "reason")


class PlaybookError(ValueError):
    """An illegal lifecycle operation."""


def canonical_json(document: Any) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"))


def document_sha256(document: Any) -> str:
    """SHA-256 of the document's canonical JSON: the version's identity."""
    return hashlib.sha256(canonical_json(document).encode()).hexdigest()


class PlaybookRegistry:
    """Append-only log of playbook versions and their statuses."""

    def __init__(self, validate: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._validate = validate
        self.entries: list[dict[str, Any]] = []
        self.documents: dict[str, dict[str, Any]] = {}
        self._status: dict[str, str] = {}
        self._parent: dict[str, str | None] = {}

    # ------------------------------------------------------------------
    def _append(self, action: str, sha: str, *, by: str, evidence: Any = None,
                reason: str = "") -> dict[str, Any]:
        sources, target = TRANSITIONS[action]
        current = self._status.get(sha)
        if current not in sources:
            raise PlaybookError(
                f"cannot {action} {sha[:12]}: status is {current or 'absent'}, "
                f"{action} needs {sorted(s or 'absent' for s in sources)}")
        entry = {
            "seq": len(self.entries), "action": action, "version_sha256": sha,
            "parent_sha256": self._parent.get(sha), "status": target, "by": by,
            "evidence": copy.deepcopy(evidence), "reason": reason,
        }
        self.entries.append(entry)
        self._status[sha] = target
        return entry

    def create(self, document: dict[str, Any], parent: str | None, by: str,
               evidence: Any = None) -> str:
        """Add a version as ``draft``. ``parent`` must already be in the log."""
        if not isinstance(document, dict):
            raise PlaybookError("a playbook document must be a mapping")
        if self._validate is not None:
            self._validate(document)
        sha = document_sha256(document)
        if sha in self._status:
            raise PlaybookError(f"version {sha[:12]} is already in the log")
        if parent is not None and parent not in self._status:
            raise PlaybookError(f"parent {parent[:12]} is not in the log")
        self.documents[sha] = copy.deepcopy(document)
        self._parent[sha] = parent
        self._append("create", sha, by=by, evidence=evidence, reason="created")
        return sha

    def propose(self, sha: str, by: str = "registry", reason: str = "proposed") -> None:
        self._append("propose", sha, by=by, reason=reason)

    def _install(self, action: str, sha: str, by: str, reason: str, evidence: Any) -> None:
        sources, _ = TRANSITIONS[action]
        if self._status.get(sha) not in sources:
            self._append(action, sha, by=by)  # raises with the reason
        previous = self.active()
        if previous is not None:
            self._append("supersede", previous, by=by, reason=f"superseded by {sha[:12]}")
        self._append(action, sha, by=by, evidence=evidence, reason=reason)

    def promote(self, sha: str, reason: str, by: str = "registry",
                evidence: Any = None) -> None:
        """Candidate -> active; the previously active version becomes ``superseded``."""
        self._install("promote", sha, by, reason, evidence)

    def force_promote(self, sha: str, reason: str, by: str = "registry",
                      evidence: Any = None) -> None:
        """Put a candidate or rejected version in service regardless of its gate."""
        self._install("force_promote", sha, by, reason, evidence)

    def reject(self, sha: str, reason: str, by: str = "registry", evidence: Any = None) -> None:
        self._append("reject", sha, by=by, evidence=evidence, reason=reason)

    def rollback(self, reason: str, by: str = "registry", evidence: Any = None) -> str:
        """Active -> rolled_back; its parent (which must be superseded) -> active again.

        Returns the hash of the restored parent.
        """
        current = self.active()
        if current is None:
            raise PlaybookError("cannot roll back: no version is active")
        parent = self._parent[current]
        if parent is None or self._status.get(parent) != SUPERSEDED:
            raise PlaybookError(
                f"cannot roll back {current[:12]}: its parent "
                f"{(parent or 'none')[:12]} is {self._status.get(parent, 'absent')}, "
                "not superseded")
        self._append("rollback", current, by=by, evidence=evidence, reason=reason)
        self._append("restore", parent, by=by, reason=f"restored after rolling back "
                                                      f"{current[:12]}")
        return parent

    def retire(self, sha: str, reason: str, by: str = "registry") -> None:
        self._append("retire", sha, by=by, reason=reason)

    # ------------------------------------------------------------------
    def status(self, sha: str) -> str | None:
        return self._status.get(sha)

    def active(self) -> str | None:
        found = [sha for sha, status in self._status.items() if status == ACTIVE]
        return found[0] if found else None

    def history(self, sha: str) -> list[dict[str, Any]]:
        return [copy.deepcopy(e) for e in self.entries if e["version_sha256"] == sha]

    def to_dict(self) -> dict[str, Any]:
        return {
            "entries": copy.deepcopy(self.entries),
            "documents": {sha: copy.deepcopy(self.documents[sha])
                          for sha in sorted(self.documents)},
        }

    def dumps(self) -> str:
        """Deterministic JSON text of the log."""
        return json.dumps(self.to_dict(), indent=1, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: dict[str, Any],
                  validate: Callable[[dict[str, Any]], None] | None = None
                  ) -> PlaybookRegistry:
        """Load a log without replaying it; call :meth:`verify_chain` to check it."""
        registry = cls(validate)
        registry.entries = copy.deepcopy(list(data.get("entries", [])))
        registry.documents = copy.deepcopy(dict(data.get("documents", {})))
        for entry in registry.entries:
            sha = entry.get("version_sha256")
            if isinstance(sha, str):
                registry._status[sha] = entry.get("status")
                if entry.get("action") == "create":
                    registry._parent[sha] = entry.get("parent_sha256")
        return registry

    def verify_chain(self) -> list[str]:
        """Replay the log; return every problem found (empty = consistent).

        Checks: entries have exactly the documented keys; ``seq`` counts from 0
        with no gap; every status follows a legal transition; every version was
        created before it was used and its parent existed when it was created;
        every later entry carries the parent recorded at creation; every stored
        document hashes to its key and every created version has its document;
        never more than one version active at once, and exactly one at the end
        once any version has been put in service.
        """
        problems: list[str] = []
        status: dict[str, str] = {}
        parents: dict[str, str | None] = {}
        ever_active = False
        for index, entry in enumerate(self.entries):
            if not isinstance(entry, dict) or set(entry) != set(ENTRY_KEYS):
                problems.append(f"entry {index}: keys must be {list(ENTRY_KEYS)}")
                continue
            if entry["seq"] != index:
                problems.append(f"entry {index}: seq {entry['seq']!r}, expected {index}")
            action, sha = entry["action"], entry["version_sha256"]
            if action not in TRANSITIONS:
                problems.append(f"entry {index}: unknown action {action!r}")
                continue
            sources, target = TRANSITIONS[action]
            if status.get(sha) not in sources:
                problems.append(f"entry {index}: {action} from {status.get(sha) or 'absent'} "
                                f"is not a legal transition")
            if entry["status"] != target:
                problems.append(f"entry {index}: {action} must leave {target}, "
                                f"log says {entry['status']!r}")
            if action == "create":
                parent = entry["parent_sha256"]
                if parent is not None and parent not in status:
                    problems.append(f"entry {index}: parent {str(parent)[:12]} not in the log")
                parents[sha] = parent
            elif sha in parents and entry["parent_sha256"] != parents[sha]:
                problems.append(f"entry {index}: parent differs from the one recorded at "
                                "creation")
            if action == "restore":
                previous = self.entries[index - 1] if index else None
                if (not isinstance(previous, dict) or previous.get("action") != "rollback"
                        or parents.get(previous.get("version_sha256")) != sha):
                    problems.append(f"entry {index}: restore must follow the rollback of a "
                                    "child of this version")
            status[sha] = target
            active = [s for s, st in status.items() if st == ACTIVE]
            ever_active = ever_active or bool(active)
            if len(active) > 1:
                problems.append(f"entry {index}: {len(active)} versions active at once")
        for sha in parents:
            document = self.documents.get(sha)
            if document is None:
                problems.append(f"version {sha[:12]}: document missing")
            elif document_sha256(document) != sha:
                problems.append(f"version {sha[:12]}: document does not hash to its id "
                                "(altered)")
        for sha in sorted(set(self.documents) - set(parents)):
            problems.append(f"document {sha[:12]} has no create entry")
        if ever_active and sum(1 for st in status.values() if st == ACTIVE) != 1:
            problems.append("no version is active at the end of the log")
        return problems
