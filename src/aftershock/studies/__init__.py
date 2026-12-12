"""Pre-registered studies run on the deterministic simulation.

Each study module implements one frozen specification under ``docs/studies/``:
it runs every condition offline (scripted controllers, no model calls), checks
the specification's validity gates before any treatment comparison, and writes
a self-contained output directory a third party can recompute from.
"""

from __future__ import annotations

from pathlib import Path

from aftershock.kernel.recorder import DestinationBusy, Reservation


def reserve_output(out_dir: Path) -> Reservation:
    """The hold a study keeps on its output directory for as long as it runs.

    A study clears, writes and finally summarises a whole directory; a second study
    into the same directory at the same time would replace runs the first has still
    to read. Taken before anything there is looked at or cleared, also with
    ``--overwrite``: that replaces the output of a study that has ended, not of one
    that is running. Use as a context manager.
    """
    try:
        return Reservation(Path(out_dir))
    except DestinationBusy as busy:
        raise DestinationBusy(
            f"{out_dir} is the output directory of another study that is still running; "
            "nothing of it is touched"
        ) from busy
