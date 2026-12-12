"""Pre-registered studies run on the deterministic simulation.

Each study module implements one frozen specification under ``docs/studies/``:
it runs every condition offline (scripted controllers, no model calls), checks
the specification's validity gates before any treatment comparison, and writes
a self-contained output directory a third party can recompute from.
"""
