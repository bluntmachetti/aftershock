"""Canonical JSON, content digests, NDJSON run records, and who may write them.

The single source of truth for hashing is canonical_json. Every tick writes
one line to ticks.ndjson, flushed immediately for crash safety.

An output directory has one writer at a time. :class:`Reservation` is an exclusive
hold on a directory; a :class:`Recorder` writes only under one, its own or one it
is lent by a caller that needs the hold for longer than the recording.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
import threading
import weakref
from pathlib import Path
from typing import Any, TextIO

from pydantic import BaseModel

from aftershock.kernel.protocol import TickRecord

try:  # advisory locks between processes: POSIX only
    import fcntl
except ImportError:  # pragma: no cover - a platform without them
    fcntl = None  # type: ignore[assignment]

TRACE_FILE = "trace.ndjson"
OBSERVATIONS_FILE = "observations.ndjson"


class DestinationBusy(FileExistsError):
    """Another execution holds the output directory: it is writing there, or is about to."""


# The directories this process holds, by (device, inode). The lock the operating
# system keeps says the same between processes; this says it between threads, also
# on a platform that has no such lock.
_HELD: set[tuple[int, int]] = set()
_HELD_GUARD = threading.Lock()

# The directory can be removed by a holder that lets go of it between being opened
# and being locked here; then it is made and opened again.
_RESERVE_ATTEMPTS = 8

# What a filesystem that keeps no such lock on a directory answers (NFS, which wants
# the file open for writing, and some shared mounts). The hold is then the table's
# alone, as on a platform without fcntl: a run there is not stopped for it.
_NO_OS_LOCK = frozenset({
    errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EBADF, errno.EINVAL,
})


def _let_go(fd: int | None, key: tuple[int, int], owner_pid: int) -> None:
    """End a hold: forget the key, drop the lock and close the descriptor.

    A process forked while the hold was live carries a copy of the descriptor. The
    lock is dropped explicitly so that such a copy does not keep it after the owner
    has let go, and only by the owner, so that the copy's end does not drop it early.
    """
    if os.getpid() == owner_pid:
        with _HELD_GUARD:
            _HELD.discard(key)
    if fd is None:
        return
    if fcntl is not None and os.getpid() == owner_pid:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    with contextlib.suppress(OSError):
        os.close(fd)


def _remove_if_unheld(path: Path) -> bool:
    """Remove an empty directory that nobody holds; whether it was removed.

    The directory is taken the way a reservation takes it, removed while it is held,
    and let go. One that another execution holds, in this process or another, is left
    where it is: a reservation tidies away only what is nobody's.
    """
    fd: int | None = None
    key: tuple[int, int] | None = None
    try:
        if fcntl is not None:
            try:
                fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if fd is None or exc.errno not in _NO_OS_LOCK:
                    return False  # gone, not a directory, or held by another execution
                os.close(fd)
                fd = None
        try:
            now = os.stat(path, follow_symlinks=False)
        except OSError:
            return False
        if not stat.S_ISDIR(now.st_mode):
            return False
        if fd is not None:
            held = os.fstat(fd)
            if (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino):
                return False
        with _HELD_GUARD:
            if (now.st_dev, now.st_ino) in _HELD:
                return False
            key = (now.st_dev, now.st_ino)
            _HELD.add(key)
        try:
            os.rmdir(path)
        except OSError:
            return False  # something is in it
        return True
    finally:
        if key is not None:
            _let_go(fd, key, os.getpid())
        elif fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


class Reservation:
    """An exclusive hold on one output directory.

    Taking it is one atomic step and never waits: the directory is free and now
    held, or :class:`DestinationBusy` is raised. Whoever is about to look at a
    destination, clear it or write to it takes the hold first and keeps it until the
    last file there is final, so two executions that choose the same directory are
    ordered before either reads it: one of them is refused, and what the other
    writes is not deleted or replaced under it.

    The hold is on the directory itself, not on its name and not on a file inside
    it: nothing is added to the directory, and the same directory reached by
    another path is the same hold. It is kept by the operating system for the
    process (``flock``), so it ends when the process does, however it ends; no
    marker is left behind for a later run to trip over. Between the threads of one
    process the same is kept by a table. On a platform without ``fcntl``, or a
    filesystem that keeps no such lock, only the table exists: threads are still
    ordered there, separate processes are not.

    The hold binds the code that takes it. It does not stop a program that writes
    to the directory without asking.

    A missing directory is created (with its missing parents) so that it can be
    held. On release, a directory this reservation created that is still empty is
    removed again, and so is each parent it created that is empty then and that
    nobody else holds: a request that is refused before it writes leaves nothing
    behind, and never takes away a directory another execution has reserved since.

    ``follow_links=False`` refuses a directory whose name is a symbolic link
    (``ValueError``); the default holds the directory the link names.
    """

    def __init__(self, directory: Path, *, follow_links: bool = True) -> None:
        self._directory = Path(directory)
        self._follow_links = follow_links
        self._fd: int | None = None
        self._key: tuple[int, int] | None = None
        self._made: list[Path] = []
        self._created = False
        self._finalizer: weakref.finalize | None = None
        self._acquire()

    # -- taking the hold -----------------------------------------------------------

    def _make(self, made: list[Path]) -> None:
        """Create the directory and its missing parents, noting in ``made`` each one
        this reservation created."""
        missing: list[Path] = []
        path = self._directory
        while not os.path.lexists(path):
            missing.append(path)
            if path.parent == path:
                break
            path = path.parent
        for path in reversed(missing):
            try:
                os.mkdir(path)
            except FileExistsError:
                continue  # made by someone else meanwhile: theirs, not ours to remove
            if path not in made:
                made.append(path)

    def _stat(self) -> os.stat_result:
        return os.stat(self._directory, follow_symlinks=self._follow_links)

    def _acquire(self) -> None:
        made: list[Path] = []  # over every attempt
        try:
            for _ in range(_RESERVE_ATTEMPTS):
                try:
                    self._make(made)
                except FileNotFoundError:
                    continue  # a parent was removed while its child was being made
                made.sort(key=lambda path: len(path.parts))  # outermost first
                if self._hold(made):
                    return
            raise DestinationBusy(
                f"{self._directory} could not be reserved: it kept being removed or "
                "replaced by another execution"
            )
        except BaseException:
            # Not held. What was made on the way is taken away again, innermost first,
            # as far as it is empty and nobody's.
            for path in sorted(made, key=lambda path: len(path.parts), reverse=True):
                if not _remove_if_unheld(path):
                    break
            raise

    def _hold(self, made: list[Path]) -> bool:
        """One attempt. True: held. False: the directory went away, try again."""
        directory = self._directory
        fd: int | None = None
        if not self._follow_links and os.path.islink(directory):
            raise ValueError(f"{directory} is a link, not a directory: it is not reserved")
        if fcntl is not None:
            flags = os.O_RDONLY | os.O_DIRECTORY
            if not self._follow_links:
                flags |= os.O_NOFOLLOW
            try:
                fd = os.open(directory, flags)
            except FileNotFoundError:
                return False
            except OSError as exc:
                if not self._follow_links and os.path.islink(directory):
                    raise ValueError(
                        f"{directory} is a link, not a directory: it is not reserved"
                    ) from exc
                raise
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise self._busy() from None
            except OSError as exc:
                os.close(fd)
                if exc.errno not in _NO_OS_LOCK:
                    raise
                fd = None
        key: tuple[int, int] | None = None
        try:
            try:
                now = self._stat()
            except FileNotFoundError:
                now = None
            if now is not None and not stat.S_ISDIR(now.st_mode):
                raise NotADirectoryError(f"{directory} is not a directory")
            if now is not None and fd is not None:
                held = os.fstat(fd)
                if (held.st_dev, held.st_ino) != (now.st_dev, now.st_ino):
                    now = None  # locked a directory this path no longer names
            if now is None:
                if fd is not None:
                    os.close(fd)
                return False
            with _HELD_GUARD:
                if (now.st_dev, now.st_ino) in _HELD:
                    raise self._busy()
                key = (now.st_dev, now.st_ino)
                _HELD.add(key)
            # A reservation that is dropped without being released lets go when it
            # is collected, and at the latest when the process ends.
            self._finalizer = weakref.finalize(self, _let_go, fd, key, os.getpid())
        except BaseException:
            # Refused, or interrupted on the way: nothing stays held.
            if key is not None:
                _let_go(fd, key, os.getpid())
            elif fd is not None:
                os.close(fd)
            raise
        self._fd, self._key, self._made = fd, key, made
        self._created = directory in made
        return True

    def _busy(self) -> DestinationBusy:
        return DestinationBusy(
            f"{self._directory} is held by another execution that is writing there, or is "
            "about to; nothing of it is touched"
        )

    # -- the hold ------------------------------------------------------------------

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def held(self) -> bool:
        return self._key is not None

    @property
    def created(self) -> bool:
        """Whether the directory did not exist until this reservation made it."""
        return self._created

    def holds(self, directory: Path) -> bool:
        """Whether this is a live hold on the directory ``directory`` names now."""
        if self._key is None:
            return False
        try:
            now = os.stat(directory, follow_symlinks=self._follow_links)
        except OSError:
            return False
        return (now.st_dev, now.st_ino) == self._key

    def still_names(self) -> bool:
        """Whether the reserved path still names the directory that is held.

        False once the directory was moved away or replaced: what is at the path now
        belongs to whoever put it there.
        """
        return self.holds(self._directory)

    def release(self) -> None:
        """End the hold. Safe to call more than once."""
        if self._key is None:
            return
        try:
            # A directory made for this hold and never written to is taken away again,
            # innermost first. The reserved directory is still held here, so nobody who
            # asks can have been let into it. Its parents are not held by this
            # reservation: each is removed only if it can be taken first, so one that
            # another execution has reserved meanwhile stays, with everything above it.
            for path in reversed(self._made):
                if path == self._directory:
                    if not self.still_names():
                        break
                    try:
                        os.rmdir(path)
                    except OSError:
                        break
                elif not _remove_if_unheld(path):
                    break
        finally:
            finalizer, self._finalizer = self._finalizer, None
            self._key, self._fd, self._made = None, None, []
            if finalizer is not None:
                finalizer()

    def __enter__(self) -> Reservation:
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


def canonical_json(obj: Any) -> str:
    """Serialize obj to compact, sorted-key JSON.

    Pydantic models are serialized via model_dump(mode="json"). Dicts use
    sorted keys recursively. ensure_ascii=True for byte-stable hashing.
    """
    if isinstance(obj, BaseModel):
        obj = obj.model_dump(mode="json")
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(obj: Any) -> str:
    """SHA-256 hexdigest of canonical_json(obj)."""
    return hashlib.sha256(canonical_json(obj).encode()).hexdigest()


class Recorder:
    """Writes run.json (manifest), ticks.ndjson (one TickRecord per line),
    world.ndjson (one world-state dict per line), trace.ndjson (one lifecycle
    event per line, when ``trace``) and observations.ndjson (one line per
    (tick, agent), when ``record_observations``)."""

    def __init__(
        self,
        out_dir: Path,
        run_id: str,
        manifest: dict[str, Any],
        *,
        trace: bool = True,
        record_observations: bool = False,
        exist_ok: bool = True,
        reservation: Reservation | None = None,
    ) -> None:
        """``exist_ok=False`` refuses (FileExistsError) a run directory that already
        holds a ``run.json`` instead of truncating that run's files.

        The recorder writes only while the run directory is reserved. Without
        ``reservation`` it takes the hold itself, before it looks at the directory,
        and keeps it until :meth:`close`: a second recorder for the directory is
        refused with :class:`DestinationBusy` for as long as this one is open. A
        caller that must own the directory for longer (from before it decides whether
        to write there until after it has finished the run's files) passes its own
        ``reservation``; that one is used and is not released here.
        """
        self._run_dir = out_dir / run_id
        self._files: list[TextIO] = []
        self._closed = False
        if reservation is None:
            try:
                self._reservation: Reservation | None = Reservation(self._run_dir)
            except DestinationBusy as busy:
                raise DestinationBusy(
                    f"{self._run_dir} is being written by another run; "
                    "nothing of it is touched"
                ) from busy
        else:
            if not reservation.holds(self._run_dir):
                raise ValueError(
                    f"the reservation given is not a live hold on {self._run_dir}"
                )
            self._reservation = None
        try:
            if not exist_ok and (self._run_dir / "run.json").exists():
                raise FileExistsError(
                    f"{self._run_dir} already holds a run; refusing to overwrite it"
                )
            self._run_dir.mkdir(parents=True, exist_ok=True)
            (self._run_dir / "run.json").write_text(
                canonical_json(manifest), encoding="utf-8"
            )
            self._ticks_file = self._open("ticks.ndjson")
            self._world_file = self._open("world.ndjson")
            self._trace_file: TextIO | None = self._open(TRACE_FILE) if trace else None
            self._obs_file: TextIO | None = (
                self._open(OBSERVATIONS_FILE) if record_observations else None
            )
        except BaseException:
            self.close()
            raise

    def _open(self, name: str) -> TextIO:
        handle = (self._run_dir / name).open("w", encoding="utf-8")
        self._files.append(handle)
        return handle

    @property
    def records_observations(self) -> bool:
        return self._obs_file is not None

    def write_tick(self, record: TickRecord, world_state: dict[str, Any] | None = None) -> None:
        """Append one canonical-JSON line for record, flushed immediately.

        If world_state is provided, also appends a line to world.ndjson.
        The caller should pass the already-computed world_state dict so we
        never recompute it here.
        """
        self._ticks_file.write(canonical_json(record) + "\n")
        self._ticks_file.flush()
        if world_state is not None:
            line = canonical_json({"tick": record.tick, "state": world_state})
            self._world_file.write(line + "\n")
            self._world_file.flush()

    def write_trace(self, events: list[dict[str, Any]]) -> None:
        """Append trace events (one canonical-JSON line each); no-op when disabled."""
        if self._trace_file is None or not events:
            return
        self._trace_file.write("".join(canonical_json(e) + "\n" for e in events))
        self._trace_file.flush()

    def write_observation(self, record: dict[str, Any]) -> None:
        """Append one observation record; no-op unless ``record_observations``."""
        if self._obs_file is None:
            return
        self._obs_file.write(canonical_json(record) + "\n")
        self._obs_file.flush()

    def write_final_summary(
        self,
        final_scores: dict[str, Any],
        cost: dict[str, Any],
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Rewrite run.json with final_scores, cost and *extra* merged into the manifest."""
        manifest_path = self._run_dir / "run.json"
        try:
            manifest: dict[str, Any] = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception:
            manifest = {}
        manifest["final_scores"] = final_scores
        manifest["cost"] = cost
        if extra:
            manifest.update(extra)
        manifest_path.write_text(canonical_json(manifest), encoding="utf-8")

    def close(self) -> None:
        """Close the run's files and end the recorder's own hold on the directory."""
        if self._closed:
            return
        self._closed = True
        try:
            for handle in self._files:
                handle.close()
        finally:
            if self._reservation is not None:
                self._reservation.release()

    def __enter__(self) -> Recorder:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    @property
    def run_dir(self) -> Path:
        return self._run_dir


def load_run(
    run_dir: Path,
) -> tuple[dict[str, Any], list[TickRecord], list[dict[str, Any]] | None]:
    """Load manifest, tick records, and optional world states from a run directory.

    Returns:
        (manifest, ticks, worlds) where worlds is a list of world-state dicts
        when world.ndjson is present, or None when absent (old run dirs load fine).
    """
    manifest: dict[str, Any] = json.loads(
        (run_dir / "run.json").read_text(encoding="utf-8")
    )
    ticks: list[TickRecord] = []
    ndjson_path = run_dir / "ticks.ndjson"
    if ndjson_path.exists():
        for line in ndjson_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                ticks.append(TickRecord.model_validate_json(line))

    worlds: list[dict[str, Any]] | None = None
    world_path = run_dir / "world.ndjson"
    if world_path.exists():
        worlds = []
        for line in world_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                worlds.append(json.loads(line))

    return manifest, ticks, worlds


def _load_ndjson(path: Path) -> list[dict[str, Any]] | None:
    if not path.exists():
        return None
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def load_trace(run_dir: Path) -> list[dict[str, Any]] | None:
    """Lifecycle trace events, or None when the run has no trace.ndjson."""
    return _load_ndjson(run_dir / TRACE_FILE)


def load_observations(run_dir: Path) -> list[dict[str, Any]] | None:
    """Observation records, or None when the run did not record them."""
    return _load_ndjson(run_dir / OBSERVATIONS_FILE)


def verify_run_files(run_dir: Path) -> list[str]:
    """Check a finalized run directory is internally consistent.

    Returns a list of problems (empty = consistent): the ``ticks_completed``
    finalized marker is present in run.json, ticks.ndjson and world.ndjson each
    hold exactly that many parseable lines, ticks are 0..n-1 consecutive, and
    every world line's tick matches the tick line at the same position. Runs
    recorded before the marker existed are reported as not finalized.
    """
    problems: list[str] = []
    try:
        manifest = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return [f"run.json unreadable: {exc}"]
    completed = manifest.get("ticks_completed")
    if not isinstance(completed, int):
        problems.append("run.json has no ticks_completed marker (run not finalized)")

    def _lines(name: str) -> list[dict[str, Any] | None] | None:
        path = run_dir / name
        if not path.exists():
            problems.append(f"{name} missing")
            return None
        out: list[dict[str, Any] | None] = []
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines()):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                problems.append(f"{name} line {i} does not parse")
                out.append(None)
        return out

    ticks = _lines("ticks.ndjson")
    worlds = _lines("world.ndjson")
    for name, rows in (("ticks.ndjson", ticks), ("world.ndjson", worlds)):
        if rows is not None and isinstance(completed, int) and len(rows) != completed:
            problems.append(f"{name} has {len(rows)} lines, expected {completed}")
    if ticks is not None:
        tick_nos = [row.get("tick") if isinstance(row, dict) else None for row in ticks]
        if tick_nos != list(range(len(tick_nos))):
            problems.append(f"ticks.ndjson ticks are not consecutive from 0: {tick_nos}")
        if worlds is not None:
            for i, (row, tick_no) in enumerate(zip(worlds, tick_nos, strict=False)):
                if isinstance(row, dict) and row.get("tick") != tick_no:
                    problems.append(
                        f"world.ndjson line {i} has tick {row.get('tick')}, expected {tick_no}"
                    )
    return problems
