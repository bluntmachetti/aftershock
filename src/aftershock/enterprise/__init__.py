"""A synthetic order-release domain: seven seats recover safely from a paused release service.

Scenarios ``healthy``, ``integrity-shared``, ``integrity-independent`` and
``routine-outage`` use a fast primary restore; the ``*-long`` variants (same
fixture except a 16-tick restore) were added after the fast-restore variants
turned out to sit at the ceiling of the primary endpoint for every safe policy.
"""
