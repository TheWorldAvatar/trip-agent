"""Start the HTTP server and configurable independent calculation workers."""
import argparse
import logging
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from uuid import uuid4
from agent.jobs.store import shared_store, start_queue_server


def launch_worker(environment):
    worker_id = str(uuid4())
    child = subprocess.Popen([sys.executable, '-m', 'agent.jobs.worker'],
                             start_new_session=True,
                             env=dict(environment, TIMELINE_WORKER_ID=worker_id))
    return child, worker_id


def check_workers(workers, children, environment):
    store = shared_store()
    for child, worker_id in list(workers.items()):
        if child.poll() is None:
            continue
        print(f"Replacing exited Timeline worker {worker_id}", flush=True)
        # Only signal the process group we created for this specific worker.
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        store.abandon_worker(worker_id)
        children.remove(child)
        del workers[child]
        replacement, identity = launch_worker(environment)
        children.append(replacement)
        workers[replacement] = identity



def main(debug_server=False):
    logging.basicConfig(level=logging.INFO)
    worker_count = int(os.environ.get('TRIP_WORKER_CONCURRENCY', '4'))
    if worker_count < 1:
        raise ValueError('TRIP_WORKER_CONCURRENCY must be a positive integer')

    # twa 0.0.10 can race to create this directory during concurrent imports.
    (Path.home() / '.twa' / 'logs').mkdir(parents=True, exist_ok=True)

    stopping = False

    def stop(signum, frame):
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    environment = os.environ.copy()
    environment.update(start_queue_server())
    children = []
    result = 0
    try:
        if os.environ.get('TIMELINE_TRIP_SCHEDULER_ENABLED', 'false').lower() == 'true':
            logging.info('Automated Timeline trip scheduler enabled. Starting scheduler process.')
            children.append(subprocess.Popen(
                [sys.executable, '-m', 'agent.jobs.scheduler'], start_new_session=True, env=environment))
        else:
            logging.info('Automated Timeline trip scheduler disabled.')
        workers = {}
        for _ in range(worker_count):
            child, identity = launch_worker(environment)
            workers[child] = identity
            children.append(child)
        server = [
            sys.executable, '-m', 'flask', 'run', '--no-reload',
            '--host', '0.0.0.0', '--port', '5000'
        ] if debug_server else [
            'gunicorn', '--bind', '0.0.0.0:5000', '--timeout', '600',
            '-w', '1', '--threads', '4', 'agent.app:app'
        ]
        children.append(subprocess.Popen(server, start_new_session=True, env=environment))
        while not stopping:
            if any(child.poll() is not None for child in children if child not in workers):
                # Let the container orchestrator restart the service.
                result = 1
                break
            check_workers(workers, children, environment)
            time.sleep(0.5)
    finally:
        # Kill process groups so Java gateway children do not survive shutdown.
        for child in children:
            try:
                os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + 8
        for child in children:
            try:
                child.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                child.wait()
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--debug-server', action='store_true', help='Serve HTTP with Flask under debugpy')
    sys.exit(main(debug_server=parser.parse_args().debug_server))
