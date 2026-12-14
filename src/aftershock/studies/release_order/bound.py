"""The most on-time releases any order could reach with the same slots and limits.

With hindsight: every order's availability, every tick's slots and every limit are
known at the start. An order with a limit inside the run must be released by it; the
others may stay unreleased. Solved exactly as a minimum-cost flow (cost 1 for each
eligible order that is not released on time).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from typing import NamedTuple


class Job(NamedTuple):
    """``first``: first tick it can be released. ``deadline``: last on-time tick.
    ``counts``: whether on-time release of it is counted. ``limit``: last tick allowed
    (None: no limit, may stay unreleased)."""

    first: int
    deadline: int
    counts: bool
    limit: int | None


class Infeasible(ValueError):
    """No schedule keeps every limit."""


def most_on_time(jobs: Sequence[Job], slots: Sequence[int]) -> int:
    """The largest number of counted jobs released by their deadline."""
    n, ticks = len(jobs), len(slots)
    source, sink, skip = n + ticks, n + ticks + 1, n + ticks + 2
    graph: list[list[int]] = [[] for _ in range(n + ticks + 3)]
    to: list[int] = []
    room: list[int] = []
    cost: list[int] = []

    def edge(a: int, b: int, capacity: int, price: int) -> None:
        for u, v, c, p in ((a, b, capacity, price), (b, a, 0, -price)):
            graph[u].append(len(to))
            to.append(v)
            room.append(c)
            cost.append(p)

    for index, job in enumerate(jobs):
        edge(source, index, 1, 0)
        last = ticks - 1 if job.limit is None else min(job.limit, ticks - 1)
        for tick in range(max(job.first, 0), last + 1):
            if slots[tick]:
                edge(index, n + tick, 1, int(job.counts and tick > job.deadline))
        if job.limit is None:
            edge(index, skip, 1, int(job.counts))
    for tick, count in enumerate(slots):
        edge(n + tick, sink, count, 0)
    edge(skip, sink, n, 0)

    total = 0
    for _ in range(n):
        far = float("inf")
        distance: list[float] = [far] * len(graph)
        through = [-1] * len(graph)
        queued = [False] * len(graph)
        distance[source] = 0
        queue = deque([source])
        while queue:
            node = queue.popleft()
            queued[node] = False
            for e in graph[node]:
                if room[e] and distance[node] + cost[e] < distance[to[e]]:
                    distance[to[e]] = distance[node] + cost[e]
                    through[to[e]] = e
                    if not queued[to[e]]:
                        queued[to[e]] = True
                        queue.append(to[e])
        if distance[sink] == far:
            raise Infeasible("no schedule keeps every limit")
        total += int(distance[sink])
        node = sink
        while node != source:
            e = through[node]
            room[e] -= 1
            room[e ^ 1] += 1
            node = to[e ^ 1]
    return sum(job.counts for job in jobs) - total
