"""Read-only clients for the systems an investigation gathers evidence from (logs, metrics,
Kubernetes, GitHub). Each one is bounded: timeouts, retries on transient errors, and hard caps
on how much it may ask for, so a bad question can't overload the system it asks."""
