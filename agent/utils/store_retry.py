"""Retry SELECTs with optional recovery for the outgoing RDF4J repository."""
from contextlib import closing
import logging
import re
import threading
import time

from agent.utils.query_ranges import is_range_failure
from agent.utils.coordination import defer_if_locked
from agent.utils.refresh_client import refresh_client

_log = logging.getLogger(__name__)
_lock = threading.Lock()
_last_refresh = None

# Shared with TripAgent and ExposureFeatureInfoAgent in the same PostGIS database.
_REFRESH_KEY = "hashtextextended('timeline:rdf4j-federation-refresh', 0)"


def _refresh_federations(cur, gateway):
    cur.execute(f"SELECT pg_try_advisory_lock({_REFRESH_KEY})")
    if not cur.fetchone()[0]:
        # Another agent owns this refresh. Let the caller retry its query.
        return
    _log.warning("Refreshing RDF4J incoming and outgoing federations before retry")
    started = time.monotonic()
    with refresh_client(gateway) as java:
        client = java("com.cmclinnovations.stack.clients.rdf4j.Rdf4jClient").getInstance()
        service = java("com.cmclinnovations.stack.services.Rdf4jService")
        client.refreshRepositoryCache(service.IN_STACK_REPO_ID)
        client.refreshRepositoryCache(service.OUT_STACK_REPO_ID)
    _log.info("Federations refreshed in %.2fs", time.monotonic() - started)


def refresh_outgoing(*, explicit=False):
    global _last_refresh
    defer_if_locked(explicit)
    if not _lock.acquire(blocking=False):
        return
    try:
        if _last_refresh is not None and time.monotonic() - _last_refresh < 60:
            return
        try:
            from agent.utils.postgis_client import postgis_client
            from agent.utils.stack_gateway import stackClientsGw
            with closing(postgis_client.connect()) as conn:
                conn.autocommit = True
                with conn.cursor() as cur:
                    _refresh_federations(cur, stackClientsGw.gateway)
        except Exception:
            _log.exception("RDF4J federation refresh failed, continuing query recovery")
        finally:
            _last_refresh = time.monotonic()
    finally:
        _lock.release()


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
            recover = self.outgoing and attempt == 2 and attempt < self.max_retries
            try:
                rows = self.java_client.executeQuery(query)
            except Exception as error:
                if recover and _transient(error):
                    _log.warning("Outgoing query failed (%s)", type(error).__name__)
                    refresh_outgoing()
                elif split_on_failure and is_range_failure(error) and (not self.outgoing or attempt > 1):
                    raise
                if attempt == self.max_retries:
                    raise
                _log.warning("Retrying SPARQL query after attempt %d", attempt)
                time.sleep(self.delay)
                continue
            if self.outgoing and required and attempt < self.max_retries and rows.isEmpty():
                if not recover:
                    time.sleep(min(0.25, self.delay))
                    continue
                _log.warning("Missing mandatory outgoing metadata")
                refresh_outgoing()
                continue
            return rows

    def __getattr__(self, name):
        return getattr(self.java_client, name)
