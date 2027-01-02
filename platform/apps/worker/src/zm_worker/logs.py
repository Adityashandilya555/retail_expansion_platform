"""The worker's log is the API's (`zm_api.logs`): the same line, and the same care with errors."""

from zm_api.logs import JsonFormatter, configure

__all__ = ["JsonFormatter", "configure"]
