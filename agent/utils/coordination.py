"""Shared Timeline lock protocol. All session locks use dedicated connections."""
from contextvars import ContextVar
from functools import wraps

_protected = ContextVar("defer_refresh", default=False)


class TrajectoryBusy(RuntimeError):
    """A scheduled check should yield to the next polling cycle."""


class RefreshRequired(RuntimeError):
    def __init__(self, explicit):
        super().__init__("Release database locks before federation recovery")
        self.explicit = explicit


def defer_if_locked(explicit):
    if _protected.get():
        raise RefreshRequired(explicit)


def restart_on_refresh(operation):
    """Unwind the complete transaction and rebuild its inputs after recovery."""
    @wraps(operation)
    def run(*args, **kwargs):
        if _protected.get():
            return operation(*args, **kwargs)
        for attempt in range(2):
            token = _protected.set(True)
            try:
                return operation(*args, **kwargs)
            except RefreshRequired as request:
                if attempt:
                    raise
                explicit = request.explicit
            finally:
                _protected.reset(token)
            from agent.utils.store_retry import refresh_outgoing
            refresh_outgoing(explicit=explicit)
    return run


def acquire_points(cur, points, *, session=True):
    function = "pg_try_advisory_lock" if session else "pg_try_advisory_xact_lock"
    for point in sorted(set(points)):
        cur.execute(f"SELECT {function}(hashtextextended(%s, 0))", ("trip-window:" + point,))
        if not cur.fetchone()[0]:
            raise TrajectoryBusy("Trajectory lock unavailable")
