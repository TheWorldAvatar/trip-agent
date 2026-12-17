"""Opt-in Timeline scheduling. The shared queue serializes work per owner."""
from datetime import datetime, timedelta, timezone
import logging
import os
import time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from agent.jobs.store import jobs

logger = logging.getLogger(__name__)


def day_bounds(day, zone_name):
    zone = ZoneInfo(zone_name)
    start = datetime.combine(day, datetime.min.time(), tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    start = start.astimezone(timezone.utc)
    end = end.astimezone(timezone.utc) - timedelta(milliseconds=1)
    if end < start:
        raise ValueError('Calendar day does not exist in this timezone')
    return {
        'lowerbound': start.isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
        'upperbound': end.isoformat(timespec='milliseconds').replace('+00:00', 'Z'),
    }


def schedule_once(database, store):
    submitted = set()
    for owner, zone, day in database.pending_timeline_days():
        if owner in submitted:
            continue
        if not zone:
            logger.warning('Skipping owner %s: missing GPS timezone or no unique latest timezone request', owner)
            continue
        try:
            payload = day_bounds(day, zone)
        except (ValueError, ZoneInfoNotFoundError):
            logger.warning('Skipping unsupported timezone or date for owner %s', owner)
            continue
        payload.update(scheduled_date=day.isoformat(), timezone=zone)
        if store.enqueue_scheduled(payload, owner):
            submitted.add(owner)
    return len(submitted)


def main():
    from agent.utils.postgis_client import postgis_client

    logging.basicConfig(level=logging.INFO)
    interval = int(os.getenv('TRIP_SCHEDULER_INTERVAL_SECONDS', '600'))
    if interval < 1:
        raise ValueError('Scheduler interval must be positive')
    logger.info('Automated Timeline trip scheduler started (interval=%d seconds)', interval)
    while True:
        try:
            count = schedule_once(postgis_client, jobs)
            logger.info('Scheduled %d Timeline trip jobs', count)
        except Exception:
            logger.exception('Could not schedule Timeline trips. Retrying next cycle.')
        time.sleep(interval)


if __name__ == '__main__':
    main()
