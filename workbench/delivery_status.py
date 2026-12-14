"""Read-only view of one project's current deliveries, not a second job store."""
import argparse
from contextlib import closing
from http.client import HTTPConnection, HTTPException
import json
import re
import time
from exact_slots import ACTIVE, digest
from scheduled_copy import phases as copy_phases

ID = r'[0-9a-f]{32}'
CODES = {'accepted': 0, 'failed': 1, 'draft': 3, 'needs_input': 3, 'awaiting_review': 3,
         'running': 6, 'verification_only': 8, 'blocked': 10, 'inspection_only': 10}


def phase(s, model, paused, copy=None):
    if copy and not s['run'] and (not model or model['disposition']!='open'):
        return copy
    # A model request precedes local verification. The underlying slot is still 'ready'.
    if s['run'] or not model:
        return s['status']
    if model['disposition'] == 'open':
        return 'model_paused' if paused and model['status'] == 'queued' else 'model_pending'
    if model['status'] in ('project_budget_blocked', 'budget_blocked'):
        return 'budget_blocked'
    return {'failed': 'model_failed', 'verify_unconfirmed': 'verify_unconfirmed',
            'cancelled': 'model_cancelled'}.get(model['disposition'], s['status'])


def snapshot(ws, pid, project=None):
    return evaluate(ws, pid, project)[0]


def evaluate(ws, pid, project=None):
    """Read CLI state and current publication eligibility from one set of inputs."""
    with closing(ws.conn()) as db:
        if project is None:
            project = db.execute('SELECT status,version FROM projects WHERE id=?', (pid,)).fetchone()
            if not project:
                raise KeyError(pid)
            slots = ws._slots(db, pid)
        else:
            slots = {s['id']: s for s in project['slots']}
        latest = {(r['slot'], r['revision']): r for r in db.execute(
            'SELECT q.slot,q.revision,q.disposition,m.status FROM slot_model_requests q '
            'JOIN role_model_calls m ON m.note=q.call AND m.project=q.project '
            'WHERE q.project=? ORDER BY q.rowid', (pid,))}
        copies = copy_phases(db,pid)
        verified = [{'slot': k, **s['board_evidence']} for k, s in slots.items()
                    if s['status'] == 'approved' and s['board_evidence']]
        gate = ws._summary_details(db, pid, project['status'], slots, verified, 'progress')

    versions = {k: s['version'] for k, s in slots.items()}
    paused = getattr(ws, 'model_dispatch_paused', False)
    items = {k: {'version': s['version'], 'required': s['required'] != 0,
                 'state': phase(s, latest.get((k, s['version'])), paused, copies.get((k,s['version']))),
                 'run_id': (s['run'] or {}).get('id')} for k, s in slots.items()}
    # Be stricter than the publication gate about already attempted optional work.
    states = {i['state'] for i in items.values()}
    if ws.restored_inspection_only:
        status = 'inspection_only'
    elif project['status'] == 'draft':
        status = 'draft'
    elif states & {'model_failed', 'failed', 'stopped', 'diagnosed', 'invalid_receipt', 'timed_out'}:
        status = 'failed'
    elif states & {'budget_blocked', 'model_paused', 'verify_unconfirmed', 'evidence_pending', 'copy_blocked', 'copy_paused'}:
        status = 'blocked'
    elif states & {'review', 'legacy_review'} or gate['required_creative_pending']:
        status = 'awaiting_review'
    elif states & (ACTIVE | {'model_pending','copy_scheduled'}):
        status = 'running'
    elif gate['all_delivered']:
        status = 'accepted'
    elif gate['verification_complete']:
        status = 'verification_only'
    elif states & {'ready', 'model_cancelled', 'draft_returned'}:
        status = 'needs_input'
    else:
        status = 'blocked'
    result = {'project_id': pid, 'revision': digest([pid, project['version'], versions]),
              'state': status, 'items': items, 'decisions': gate['required_creative_pending']}
    # An optional job still running is not a reversal of required approvals.
    completion = 'completed' if gate['all_delivered'] else 'verification_completed' if gate['verification_complete'] else None
    return result, completion


def read(port, pid, seconds):
    # No proxies, redirects, remote URLs, credentials or full workspace response.
    with closing(HTTPConnection('127.0.0.1', port, timeout=seconds)) as conn:
        conn.request('GET', '/api/job?project_id=' + pid)
        response = conn.getresponse()
        if response.status == 404:
            raise LookupError
        if response.status != 200 or response.headers.get_content_type() != 'application/json':
            raise ValueError
        data = json.loads(response.read(1048576))
    if (not isinstance(data, dict) or set(data) != {'project_id', 'revision', 'state', 'items', 'decisions'}
            or data['project_id'] != pid or data['state'] not in CODES
            or not re.fullmatch(r'[0-9a-f]{64}', data['revision']) or not isinstance(data['items'], dict)
            or type(data['decisions']) is not int):
        raise ValueError
    for sid, row in data['items'].items():
        if (not re.fullmatch(ID, sid) or not isinstance(row, dict)
                or set(row) != {'version', 'state', 'required', 'run_id'}
                or type(row['required']) is not bool or type(row['version']) is not int
                or not re.fullmatch(r'[a-z_]{1,32}', row['state'])
                or (row['run_id'] is not None and not re.fullmatch(ID, row['run_id']))):
            raise ValueError
    return data


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def command(argv):
    parser = Parser(prog='launch.py job', allow_abbrev=False,
                    description='只查当前项目交付。退出或等待超时都不会停止、批准或重发任务。')
    parser.add_argument('action', choices=['status', 'wait'])
    parser.add_argument('project_id', help='项目计划中的完整编号')
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--revision', help='锁定上次查询的 revision，返工换版时不追新版本')
    parser.add_argument('--timeout', type=float, help='wait 的最长等待秒数，默认 60')
    parser.add_argument('--on-input', choices=['exit', 'wait'], help='wait 遇到待审或待提交是否继续等，默认退出')
    last = None

    def finish(reason, code):
        print(json.dumps({'outcome': reason, 'exit_code': code, 'snapshot': last}))
        return code

    try:
        a = parser.parse_args(argv)
        waiting = a.action == 'wait'
        if (not re.fullmatch(ID, a.project_id) or not 1 <= a.port <= 65535
                or (a.revision is not None and not re.fullmatch(r'[0-9a-f]{64}', a.revision))
                or (a.timeout is not None and not 0.05 <= a.timeout <= 86400)
                or (not waiting and (a.timeout is not None or a.on_input))):
            raise ValueError
    except ValueError:
        return finish('invalid_arguments', 2)
    end = time.monotonic() + (a.timeout or 60)
    pin = a.revision
    try:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                return finish('timeout', 4)
            last = read(a.port, a.project_id, min(3, left))
            if pin is not None and last['revision'] != pin:
                return finish('revision_changed', 9)
            pin = last['revision']
            state = last['state']
            if waiting and time.monotonic() >= end:
                return finish('timeout', 4)
            if not waiting or not (state == 'running' or
                                   (a.on_input == 'wait' and state in ('awaiting_review', 'needs_input'))):
                return finish(state, CODES[state])
            time.sleep(max(0, min(.35, end - time.monotonic())))
    except KeyboardInterrupt:
        return finish('interrupted', 130)
    except LookupError:
        return finish('not_found', 7)
    except (OSError, HTTPException, ValueError, TypeError, RecursionError):
        if waiting and time.monotonic() >= end:
            return finish('timeout', 4)
        return finish('unavailable', 5)

