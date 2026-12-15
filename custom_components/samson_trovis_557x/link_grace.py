"""Bridge short Modbus link outages with the last good TROVIS values.

Kept free of Home Assistant imports so it can be unit-tested directly.

Behind an ESPHome serial/TCP bridge the link drops for a few seconds now and
then (ESP reboot, Wi-Fi roaming). Without this, every such drop turns all
TROVIS entities unavailable for a full poll interval, which wakes every
automation that watches them. A link error is bridged while the last good poll
is at most ``grace_seconds`` old; after that the error surfaces so entities
turn unavailable and safety logic (frost warning, standby return) sees it.
"""

from __future__ import annotations

# How long the coordinator may keep the last good values while the link is
# down, and how often it retries in that state.
LINK_GRACE_SECONDS = 180.0
DEGRADED_RETRY_SECONDS = 15.0


class LinkGrace:
    """Decide whether a failed poll may keep the last good values.

    Pure bookkeeping without a clock of its own: the caller passes monotonic
    timestamps.
    """

    def __init__(self, grace_seconds: float = LINK_GRACE_SECONDS) -> None:
        if grace_seconds < 0:
            raise ValueError("grace_seconds must be non-negative")
        self.grace_seconds = grace_seconds
        self.last_success: float | None = None
        self.failures = 0  # consecutive bridged failures

    def success(self, now: float) -> int:
        """Record a good poll; return how many bridged failures it ended."""
        ended, self.failures = self.failures, 0
        self.last_success = now
        return ended

    def bridge(self, now: float) -> bool:
        """Return True if this failure may be bridged with the last values."""
        if self.last_success is None or now - self.last_success > self.grace_seconds:
            return False
        self.failures += 1
        return True

    def age(self, now: float) -> float:
        """Seconds since the last good poll (inf if there was none)."""
        return float("inf") if self.last_success is None else now - self.last_success
