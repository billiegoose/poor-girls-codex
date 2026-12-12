"""Bounded, session-scoped diagnostics for the ACP execution queue.

The registry lock never covers tool execution, subprocess waits or browser I/O.
Child telemetry is private, temporary and read without contacting the child.
"""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
import time
from typing import Any

from camera_bridge import TIMEOUT_SECONDS as CAMERA_TIMEOUT
from toolcall_lib import DEFAULT_TIMEOUT, timeout_seconds

HISTORY_LIMIT = 20
TAIL_BYTES = 1024
current_call: ContextVar[tuple[QueueStatus, str] | None] = ContextVar('queue_status_call', default=None)


def configured_timeout(call: dict[str, Any]) -> int | float | None:
    if call['tool'] in {'run', 'find', 'tree'}:
        try:
            return timeout_seconds(call)
        except (TypeError, ValueError, OverflowError):
            return None
    if call['tool'] in {'status', 'diff'}:
        return DEFAULT_TIMEOUT
    if call['tool'] == 'camera':
        return CAMERA_TIMEOUT
    return None


def tail(path: Path) -> str:
    try:
        with path.open('rb') as stream:
            stream.seek(max(0, os.fstat(stream.fileno()).st_size - TAIL_BYTES))
            return stream.read(TAIL_BYTES).decode('utf-8', errors='replace')
    except OSError:
        return ''


def process_table() -> dict[int, tuple[int, str]] | None:
    """Best-effort POSIX process tree, with no dependency on a running tool."""
    try:
        result = subprocess.run(['ps', '-axo', 'pid=,ppid=,comm='], capture_output=True,
                                text=True, timeout=1, check=True)
        rows = {}
        for line in result.stdout.splitlines():
            pid, parent, name = line.strip().split(None, 2)
            rows[int(pid)] = (int(parent), Path(name).name)
        return rows
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def descendants(wrapper: int, table: dict[int, tuple[int, str]]) -> list[dict[str, Any]]:
    if wrapper not in table:
        return []
    found = {wrapper}
    while True:
        children = {pid for pid, (parent, _) in table.items() if parent in found} - found
        if not children:
            break
        found.update(children)
    return [{'pid': pid, 'parent_pid': table[pid][0], 'executable': table[pid][1],
             'role': 'tool interpreter' if pid == wrapper else 'descendant'} for pid in sorted(found)]


def read_telemetry(directory: str | None) -> dict[str, Any]:
    if directory is None:
        return {}
    root = Path(directory)
    try:
        process = json.loads((root / 'process.json').read_text())
    except (OSError, ValueError):
        return {}
    return {
        'process': process,
        'recent_stdout': tail(root / 'stdout'),
        'recent_stderr': tail(root / 'stderr'),
    }


class QueueStatus:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.records: dict[str, dict[str, Any]] = {}

    def admit(self, session: str, calls: list[dict[str, Any]]) -> tuple[str, ...]:
        now = time.monotonic()
        keys = []
        with self.lock:
            for index, call in enumerate(calls):
                key = secrets.token_hex(12)
                keys.append(key)
                self.records[key] = {
                    'id': call.get('id', str(index)), 'tool': call['tool'], 'session': session,
                    'state': 'queued', 'queued_at': now, 'started_at': None, 'finished_at': None,
                    'timeout_seconds': configured_timeout(call), 'delivery_state': 'pending',
                    'delivery_id': None, 'delivery_format': None, 'delivered_to_chatgpt': False,
                }
        return tuple(keys)

    def start(self, key: str) -> None:
        with self.lock:
            self.records[key].update(state='running', started_at=time.monotonic())

    def observe_process(self, key: str, directory: str, pid: int) -> None:
        with self.lock:
            self.records[key].update(_directory=directory, wrapper_pid=pid)

    def end_process(self, key: str, directory: str) -> None:
        telemetry = read_telemetry(directory)
        with self.lock:
            record = self.records[key]
            record.update(telemetry)
            record.pop('_directory', None)
            record.pop('wrapper_pid', None)
            if 'process' in record:
                record['process']['active'] = False

    def finish(self, key: str, result: dict[str, Any]) -> None:
        with self.lock:
            record = self.records[key]
            if record['finished_at'] is not None:
                return
            success = result.get('ok') is True and not (
                record['tool'] == 'run' and result.get('exit_code', 0) != 0)
            record.update(state='completed' if success else 'failed', finished_at=time.monotonic())
            for field in ('exit_code', 'skipped'):
                if field in result:
                    record[field] = result[field]
            if not success and 'error' in result:
                record['error'] = str(result['error'])[:TAIL_BYTES]
            for field in ('stdout', 'stderr'):
                if 'recent_' + field not in record and isinstance(result.get(field), str):
                    record['recent_' + field] = result[field][-TAIL_BYTES:]
            self._prune(record['session'].split('::', 1)[0])

    def delivery(self, keys: tuple[str, ...], state: str, *, delivery_id: str | None = None,
                 compact: bool | None = None) -> None:
        with self.lock:
            for key in keys:
                record = self.records.get(key)
                if record is None:
                    continue
                record.update(delivery_state=state, delivered_to_chatgpt=state == 'acknowledged')
                if delivery_id is not None:
                    record['delivery_id'] = delivery_id
                if compact is not None:
                    record['delivery_format'] = 'summary' if compact else 'full'
                if state == 'pending':
                    record['delivery_id'] = None
                    record['delivery_format'] = None
                self._prune(record['session'].split('::', 1)[0])

    def _prune(self, root: str) -> None:
        # Never evict queued/running calls or completed results awaiting submission.
        terminal = [key for key, row in self.records.items()
                    if row['session'].split('::', 1)[0] == root and row['finished_at'] is not None
                    and row['delivery_state'] in {'acknowledged', 'discarded', 'unconfirmed', 'failed'}]
        terminal.sort(key=lambda key: self.records[key]['finished_at'])
        for key in terminal[:-HISTORY_LIMIT]:
            del self.records[key]

    def snapshot(self, root: str) -> dict[str, Any]:
        now = time.monotonic()
        with self.lock:
            rows = deepcopy([row for row in self.records.values()
                             if row['session'] == root or row['session'].startswith(root + '::')])
        table = process_table() if any(row.get('wrapper_pid') is not None for row in rows) else None
        counts = dict.fromkeys(('queued', 'running', 'completed', 'failed'), 0)
        active, finished = [], []
        for row in rows:
            counts[row['state']] += 1
            queued, started, ended = (row.pop(field) for field in ('queued_at', 'started_at', 'finished_at'))
            row['elapsed_seconds'] = round(max(0, (ended if ended is not None else now) - (started if started is not None else queued)), 3)
            row['queued_seconds'] = round(max(0, (started if started is not None else ended if ended is not None else now) - queued), 3)
            directory = row.pop('_directory', None)
            if directory:
                row.update(read_telemetry(directory))
            processes = []
            wrapper = row.pop('wrapper_pid', None)
            process = row.pop('process', None)
            if wrapper is not None:
                if table is not None:
                    processes = descendants(wrapper, table)
                    for entry in processes:
                        if process and entry['pid'] == process['pid']:
                            entry.update(role='command', timeout_seconds=process['timeout_seconds'])
                else:
                    processes.append({'pid': wrapper, 'role': 'tool interpreter'})
                    if process and process.get('active'):
                        processes.append({k: v for k, v in process.items() if k != 'active'})
                row['process_observation'] = 'os_snapshot' if table is not None else 'last_reported'
            row['active_subprocesses'] = processes
            if row['state'] in {'queued', 'running'}:
                active.append(row)
            else:
                finished.append((ended, row))
        # Keep the diagnostic response bounded, even when a long batch has
        # accumulated many completed-but-not-yet-delivered results.
        # Undelivered results are more useful than acknowledged history.
        recent = [row for _, row in sorted(finished, key=lambda item: (
            item[1]['delivery_state'] != 'acknowledged', item[0]), reverse=True)[:HISTORY_LIMIT]]
        delivery_counts: dict[str, int] = {}
        for _, row in finished:
            state = row['delivery_state']
            delivery_counts[state] = delivery_counts.get(state, 0) + 1
        return {'scope': root, 'counts': counts, 'delivery_counts': delivery_counts,
                'calls': active + recent, 'omitted_finished_calls': len(finished) - len(recent),
                'history_limit': HISTORY_LIMIT}

    def forget(self, root: str) -> None:
        with self.lock:
            for key in list(self.records):
                session = self.records[key]['session']
                if session == root or session.startswith(root + '::'):
                    del self.records[key]

    def export(self) -> dict[str, Any]:
        with self.lock:
            return deepcopy(self.records)

    def restore(self, records: dict[str, Any]) -> None:
        with self.lock:
            self.records = records
