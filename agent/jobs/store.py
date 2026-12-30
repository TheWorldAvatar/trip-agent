"""Small in-memory job store, shared with child processes via a local manager."""
from collections import deque
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from multiprocessing.managers import BaseManager
import os
import threading
from uuid import uuid4


def now():
    return datetime.now(timezone.utc)


class JobStore:
    def __init__(self):
        self._jobs = {}
        self._manual = deque()
        self._scheduled = deque()
        self._active = {}  # owner -> ordered IDs of queued and running jobs
        self._finished = deque()
        self._failed_days = {}
        self._running_owners = set()
        self._worker_jobs = {}
        self._lock = threading.RLock()

    def initialize(self):
        pass

    def enqueue(self, payload, owner_id=None):
        return self._enqueue(payload, owner_id, self._manual)

    def _enqueue(self, payload, owner_id, queue):
        with self._lock:
            job_id = str(uuid4())
            self._jobs[job_id] = {
                'id': job_id, 'owner_id': owner_id, 'payload': deepcopy(payload),
                'status': 'queued', 'stage': 'queued', 'result': None, 'error': None,
                'worker_id': None, 'created_at': now(), 'started_at': None,
                'finished_at': None, 'heartbeat_at': None,
            }
            queue.append(job_id)
            if owner_id is not None:
                self._active.setdefault(owner_id, {})[job_id] = None
            return job_id

    def enqueue_scheduled(self, payload, owner_id):
        """Atomically defer to outstanding work and cool down failed days."""
        with self._lock:
            if not owner_id or owner_id in self._active:
                return None
            key = (owner_id, payload['scheduled_date'], payload.get('timezone'))
            failed = self._failed_days.get(key)
            if failed and now() - self._jobs[failed]['finished_at'] < timedelta(hours=1):
                return None
            return self._enqueue(payload, owner_id, self._scheduled)

    def _purge_finished(self):
        cutoff = now() - timedelta(hours=24)
        while self._finished:
            job_id, key = self._finished[0]
            if self._jobs[job_id]['finished_at'] > cutoff:
                break
            self._finished.popleft()
            del self._jobs[job_id]
            if self._failed_days.get(key) == job_id:
                del self._failed_days[key]

    def get(self, job_id):
        with self._lock:
            self._purge_finished()
            job = self._jobs.get(str(job_id))
            if job is None:
                return None
            return deepcopy({k: v for k, v in job.items() if k not in ('payload', 'worker_id')})

    def active_for_owner(self, owner_id):
        with self._lock:
            return [self.get(job_id) for job_id in self._active.get(owner_id, ())]

    def claim(self, worker_id):
        with self._lock:
            # Worker polling also expires history while the queue is idle.
            self._purge_finished()
            return self._claim(self._manual, worker_id) or self._claim(self._scheduled, worker_id)

    def _claim(self, queue, worker_id):
        for index, job_id in enumerate(queue):
            job = self._jobs[job_id]
            owner_id = job['owner_id']
            if owner_id in self._running_owners:
                continue
            del queue[index]
            self._worker_jobs[str(worker_id)] = job_id
            job.update(status='running', stage='starting', worker_id=str(worker_id),
                       started_at=now(), heartbeat_at=now())
            if owner_id is not None:
                self._running_owners.add(owner_id)
            return deepcopy({k: job[k] for k in ('id', 'owner_id', 'payload')})
        return None

    def abandon_worker(self, worker_id):
        # Supervisor calls only after the child has exited.
        with self._lock:
            job_id = self._worker_jobs.get(worker_id)
            if job_id:
                self.finish(job_id, worker_id, error="Worker exited")

    def heartbeat(self, job_id, worker_id):
        self._change(job_id, worker_id, heartbeat_at=now())

    def progress(self, job_id, worker_id, stage):
        self._change(job_id, worker_id, stage=stage, heartbeat_at=now())

    def finish(self, job_id, worker_id, result=None, error=None):
        changes = dict(status='failed' if error else 'succeeded', result=result,
                       error=error, finished_at=now())
        if not error:
            changes['stage'] = 'completed'
        self._change(job_id, worker_id, **changes)

    def _change(self, job_id, worker_id, **changes):
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job and job['status'] == 'running' and job['worker_id'] == str(worker_id):
                job.update(changes)
                if job['status'] in ('succeeded', 'failed'):
                    self._worker_jobs.pop(str(worker_id), None)
                    owner = job['owner_id']
                    if owner is not None:
                        self._running_owners.discard(owner)
                        del self._active[owner][job_id]
                        if not self._active[owner]:
                            del self._active[owner]
                    payload = job['payload']
                    key = None
                    if job['status'] == 'failed' and 'scheduled_date' in payload:
                        key = (owner, payload['scheduled_date'], payload.get('timezone'))
                        self._failed_days[key] = job_id
                    self._finished.append((job_id, key))


_store = JobStore()


def shared_store():
    return _store


class TripQueueManager(BaseManager):
    pass


TripQueueManager.register('get_store', callable=shared_store)


def start_queue_server():
    """Owned by the launcher, so jobs survive an API worker restart only."""
    secret = os.urandom(32)
    manager = TripQueueManager(address=('127.0.0.1', 0), authkey=secret)
    server = manager.get_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return {'TRIP_QUEUE_PORT': str(server.address[1]), 'TRIP_QUEUE_AUTHKEY': secret.hex()}


class QueueClient:
    def __init__(self):
        self._proxy = None
        self._manager = None
        self._lock = threading.Lock()

    def _store(self):
        with self._lock:
            if self._proxy is None:
                if 'TRIP_QUEUE_PORT' not in os.environ or 'TRIP_QUEUE_AUTHKEY' not in os.environ:
                    raise RuntimeError('Start the API and calculation worker with python -m agent.run')
                manager = TripQueueManager(
                    address=('127.0.0.1', int(os.environ['TRIP_QUEUE_PORT'])),
                    authkey=bytes.fromhex(os.environ['TRIP_QUEUE_AUTHKEY']))
                manager.connect()
                self._proxy = manager.get_store()
                self._manager = manager
            return self._proxy

    def __getattr__(self, name):
        return getattr(self._store(), name)


jobs = QueueClient()
