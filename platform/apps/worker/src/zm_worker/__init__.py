import threading

__version__ = "0.0.0"

stopping = threading.Event()
"""Set on a stop signal: the mail loops give back what they have not sent (issue 707)."""
