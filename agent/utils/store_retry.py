"""Retry SELECTs with optional recovery for the outgoing RDF4J repository."""
import logging
import re
import threading
import time

from agent.utils.query_ranges import is_range_failure

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_last_refresh = None


def refresh_outgoing():
    global _last_refresh
    with _lock:
        if _last_refresh is not None and time.monotonic() - _last_refresh < 60:
            return
        try:
            from agent.utils.stack_gateway import stack_clients_view as view
            _log.warning("Refreshing outgoing RDF4J repository before retry")
            view.Rdf4jClient.getInstance().refreshRepositoryCache(view.Rdf4jService.OUT_STACK_REPO_ID)
        except Exception:
            _log.exception("Outgoing cache refresh failed, continuing query recovery")
        finally:
            _last_refresh = time.monotonic()


def _transient(error):
    status = re.search(r"(?i)(?:http|status(?: code)?|response code)\D{0,12}([45]\d\d)\b", str(error))
    if status:
        return status[1] in {"500", "502", "503", "504"}
    return isinstance(error, (TimeoutError, ConnectionError)) or is_range_failure(error)


class RetryRemoteStoreClient:
    def __init__(self, java_client, max_retries=3, delay=10, *, outgoing=False):
        self.java_client = java_client
        self.max_retries = max_retries
        self.delay = delay
        self.outgoing = outgoing

    def executeQuery(self, query, *, split_on_failure=False, required=False):
        for attempt in range(1, self.max_retries + 1):
            recover = self.outgoing and attempt == 1 and attempt < self.max_retries
            try:
                rows = self.java_client.executeQuery(query)
            except Exception as error:
                if recover and _transient(error):
                    _log.warning("Outgoing query failed (%s)", type(error).__name__)
                    refresh_outgoing()
                elif split_on_failure and is_range_failure(error):
                    raise
                if attempt == self.max_retries:
                    raise
                _log.warning("Retrying SPARQL query after attempt %d", attempt)
                time.sleep(self.delay)
                continue
            if recover and required and rows.isEmpty():
                _log.warning("Missing mandatory outgoing metadata")
                refresh_outgoing()
                continue
            return rows

    def __getattr__(self, name):
        return getattr(self.java_client, name)
