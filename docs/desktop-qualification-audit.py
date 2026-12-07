#!/usr/bin/env python3
"""Read-only audit of the retained native T3 desktop qualification fixture."""
import collections
import datetime
import json
import pathlib
import sqlite3
import sys

MARKERS = ('STEERING_ACK', 'STOP_RECOVERY_OK', 'PGC_IMAGE_ACK',
           'PGC_IMAGE_TEST_COMPLETE', 'ORCHID-817')


def main(path):
    with sqlite3.connect(pathlib.Path(path).resolve().as_uri() + '?mode=ro', uri=True) as db:
        counts = collections.Counter()
        threads = set()
        for thread, role, payload in db.execute(
            'SELECT thread_id, role, payload_json FROM orchestration_v2_projection_messages'
        ):
            for marker in MARKERS:
                if marker in payload:
                    counts[(role, marker)] += 1
                    if marker == 'PGC_IMAGE_ACK':
                        threads.add(thread)
        assert len(threads) == 1, 'Expected one image qualification thread'
        for marker in MARKERS:
            for role in ('user', 'assistant'):
                assert counts[(role, marker)] == 1, (role, marker, counts[(role, marker)])
        thread = next(iter(threads))
        events = []
        for at, payload in db.execute(
            "SELECT occurred_at, payload_json FROM orchestration_events WHERE event_type='turn-item.updated' ORDER BY sequence"
        ):
            data = json.loads(payload)
            item = data.get('item', data.get('turnItem', data))
            if not isinstance(item, dict) or item.get('threadId') != thread:
                continue
            events.append((at, item))
        starts = [(at, item) for at, item in events if item.get('type') == 'command_execution' and item.get('status') == 'running' and 'PGC_IMAGE_TEST_DONE' in json.dumps(item)]
        assert len(starts) == 1, 'Expected one timed image probe command'
        started, command = starts[0]
        done = [(at, item) for at, item in events if item.get('id') == command['id'] and item.get('status') == 'completed']
        assert len(done) == 1 and done[0][1].get('exitCode') == 0, 'Original command did not complete successfully'
        acknowledgments = [(at, item) for at, item in events if item.get('type') == 'assistant_message' and 'Red PGC_IMAGE_ACK' in str(item.get('text', ''))]
        assert acknowledgments, 'Missing image acknowledgment'
        ack, assistant = acknowledgments[0]
        completions = [(at, item) for at, item in acknowledgments if item.get('id') == assistant['id'] and item.get('status') == 'completed' and 'PGC_IMAGE_TEST_COMPLETE' in str(item.get('text', ''))]
        assert len(completions) == 1, 'Missing original assistant completion'
        finished = done[0][0]
        assert started < ack < finished < completions[0][0], 'Unexpected event order'
        seconds = (datetime.datetime.fromisoformat(finished) - datetime.datetime.fromisoformat(ack)).total_seconds()
        print('PASS: distinct message counts for all five markers, one per role')
        print(f'PASS: image acknowledgment preceded successful command completion by {seconds:.3f} seconds')
        print('PASS: original assistant message completed with the same identity')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: desktop-qualification-audit.py STATEV2_SQLITE')
    main(sys.argv[1])
