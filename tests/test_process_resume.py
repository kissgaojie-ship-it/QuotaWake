"""Executable offline replay. Real tick, worker & stdio pipes; no Codex or live IDs."""
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve()
SCRIPTS = HERE.parents[1] / 'skills/codex-usage/scripts'
THREAD, FAILED, NEW, DISTRACTOR = [
    '00000000-0000-4000-8000-%012d' % i for i in (100, 200, 300, 400)
]


def ts(hms):
    return int(datetime.fromisoformat('2030-01-01T' + hms + '+00:00').timestamp())


RESET = ts('13:00:00')
FAILED_AT = ts('09:15:00')
LATE_CLEAR = ts('13:20:00')
SKIP = ('cancel', 'workspace_cancel', 'workspace_auth', 'workspace_context', 'workspace_switch')


def fake_server(root, scenario, clock):
    """This is the only server the client can launch during the test."""
    owns = False
    clear_at = LATE_CLEAR if scenario == 'workspace_late' else RESET
    blocked = ts('09:05:00') <= clock < clear_at
    weekly = scenario == 'weekly'
    workspace = scenario.startswith('workspace')
    before = clock < RESET
    q = dict(limitId='codex', spendControlReached=False, rateLimitReachedType=None)
    if workspace and blocked:
        q.update(rateLimitReachedType='workspace_owner_credits_depleted')
    q.update(primary=dict(usedPercent=100 if blocked and not weekly and not workspace else 42,
                          windowDurationMins=300, resetsAt=RESET if before and not weekly else RESET+18000),
             secondary=dict(usedPercent=100 if blocked and weekly else 82, windowDurationMins=10080,
                            resetsAt=RESET if before and weekly else RESET+425000))
    row = dict(id=THREAD, source="vscode", originator="Codex Desktop", model="offline",
               modelProvider="openai", historyMode="paginated", ephemeral=False, updatedAt=FAILED_AT,
               status={"type":"notLoaded"})
    err = "Your workspace is out of credits. Add credits to continue." if workspace else "Usage limit"
    for raw in sys.stdin:
        msg = json.loads(raw)
        m, p = msg["method"], msg["params"]
        if m == 'initialized':
            continue
        tid = p.get("threadId")
        response = {}
        with (root / 'calls').open('a', encoding='utf-8') as f:
            print(json.dumps([clock, m, tid]), file=f)
        if m == 'initialize':
            result = {}
        elif m == 'account/rateLimits/read':
            identity = 'personal' if scenario == 'workspace_switch' and not before else 'offline'
            result = dict(accountId=identity, ordinaryUsageAllowed=not blocked,
                          rateLimits=q, rateLimitsByLimitId={"codex": q})
        elif m == 'thread/list':
            rows = [row, dict(row, id=DISTRACTOR)]
            result = dict(data=[r for r in rows if r["id"] in p.get("includedThreadIds", [THREAD, DISTRACTOR])])
        elif m == 'thread/turns/list':
            assert p['itemsView']=='notLoaded' and p['limit']==1
            turn = dict(id=FAILED, status="failed", itemsView="notLoaded", completedAt=FAILED_AT,
                        error=dict(codexErrorInfo="usageLimitExceeded", message=err))
            if tid == DISTRACTOR or (scenario in ('cancel', 'workspace_cancel') and not before):
                turn.update(id=NEW, status='interrupted', error=None)
            elif not before and scenario in ('workspace_auth', 'workspace_context'):
                # The user tried again after preflight. Even if the text still
                # mentions workspace credits, the new structured error wins.
                code = 'unauthorized' if scenario == 'workspace_auth' else 'contextWindowExceeded'
                turn.update(id=NEW, completedAt=RESET-5,
                            error=dict(codexErrorInfo=code, message=err))
            result = dict(data=[turn], itemsRevision='r1')
        elif m == 'thread/read':
            assert tid == THREAD
            result = dict(thread=row)
        elif m == 'thread/queue/list':
            result = dict(data=[])
        elif m == 'thread/resume':
            assert not blocked and tid == THREAD
            if scenario == 'busy':
                response['error'] = dict(code=-32600, message='thread already has an active writer')
            else:
                owns = True
                row.update(status={'type':'idle'},canAcceptDirectInput=True)
                result = dict(thread=row, model='offline', itemsRevision='r1')
        elif m == 'turn/start':
            assert owns and tid == THREAD and clock >= RESET
            assert p['input'] == [dict(type='text', text='继续', text_elements=[])]
            if scenario == 'lost':
                return
            result = dict(turn=dict(id=NEW, status='inProgress'))
        else:
            raise AssertionError(m)
        if not response:
            response['result'] = result
        print(json.dumps(dict(response, id=msg['id'])), flush=True)
        if m == 'turn/start':
            print(json.dumps(dict(method='turn/completed', params=dict(
                threadId=THREAD, turn=dict(id=NEW,status="completed")))), flush=True)


def replay_env(root, case, clock):
    # Never inherit a real user profile, Codex home, or Python user packages.
    home = str(root)
    env = dict(HOME=home, USERPROFILE=home, LOCALAPPDATA=home, APPDATA=home,
               TEMP=home, TMP=home, TMPDIR=home, CODEX_HOME=str(root / 'nonexistent'),
               REPLAY_ROOT=home, REPLAY_CASE=case, REPLAY_CLOCK=str(clock),
               PYTHONUTF8='1', PYTHONIOENCODING='utf-8', PYTHONNOUSERSITE='1')
    if os.name == 'nt':
        system_root = os.environ['SystemRoot']
        env.update(SystemRoot=system_root, WINDIR=system_root,
                   PATH=str(Path(system_root) / 'System32'))
    else:
        env['PATH'] = '/usr/bin:/bin'
    return env


def replay_guard(mode, *, windows):
    # Only a tick may spawn a worker. The synthetic RPC server has no children.
    flags = {'--tick': ('--server', '--worker'), '--enable': ('--server',),
             '--worker': ('--server',), '--server': ()}[mode]
    allowed = [[sys.executable, '-B', str(HERE), flag] for flag in flags]
    if windows:
        # Windows audits the final CreateProcess command line, not argv.
        allowed = [subprocess.list2cmdline(argv) for argv in allowed]

    def guard(event, args):
        if event.startswith('socket.'):
            raise AssertionError('offline only')
        if event == 'subprocess.Popen':
            executable, argv = args[:2]
            if argv not in allowed or not (executable == sys.executable or
                                            (windows and executable is None)):
                raise AssertionError('unexpected child')
    return guard


def driver(mode):
    root = Path(os.environ['REPLAY_ROOT'])
    if root != Path.home() or not (root / 'offline').is_file():
        raise AssertionError('isolated replay home required')
    sys.addaudithook(replay_guard(mode, windows=os.name == 'nt'))
    scenario = os.environ['REPLAY_CASE']
    clock = int(os.environ['REPLAY_CLOCK'])
    if mode == '--server':
        fake_server(root, scenario, clock)
        return
    sys.path.insert(0, str(SCRIPTS))
    import autoresume as app
    app.__file__ = str(HERE)
    app.ROOT = root / 'data'
    app.usage.discover_codex_binary = lambda: 'mock-only'
    app.Monitor.command = app.Writer.command = lambda *args: [sys.executable, '-B', str(HERE), '--server']
    app.time.time = lambda: clock
    request = app.Monitor.request
    def delayed(self, method, *args, **kwargs):
        nonlocal clock
        answer = request(self,method,*args,**kwargs)
        if method == 'account/rateLimits/read':
            clock += 2
            # A child spawned after this read sees the advanced wall clock.
            os.environ['REPLAY_CLOCK'] = str(clock)
        return answer
    app.Monitor.request = delayed
    rc = app.main([mode])
    if mode == '--worker':
        (root / 'worker-tmp').write_text(str(rc), encoding='utf-8')
        (root / 'worker-tmp').replace(root / 'worker-done')
    raise SystemExit(rc)


class ProcessReplay(unittest.TestCase):
    def replay(self, case):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name).resolve()
            (root/'offline').touch()
            def step(clock, command='--tick'):
                env = replay_env(root, case, clock)
                marker = root/'worker-done'
                marker.unlink(missing_ok=True)
                result = subprocess.run([sys.executable,'-B',str(HERE),command],
                                        capture_output=True, encoding='utf-8', check=True,
                                        timeout=15, env=env)
                status = json.loads(result.stdout)
                if any(x['state']=='queued' for x in status['tasks']):
                    end = time.monotonic()+8
                    while not marker.exists() and time.monotonic()<end:
                        time.sleep(0.02)
                    self.assertEqual(marker.read_text(encoding='utf-8'), "0")
                return json.loads((root/'data/state.json').read_text(encoding='utf-8'))
            step(ts('08:00:00'),'--enable')
            step(ts('09:00:00'))
            self.assertTrue(step(ts('09:05:00'))['enabled'])
            pre = step(RESET-180)
            self.assertTrue(pre['enabled'])
            self.assertNotIn('turn/start',(root/'calls').read_text(encoding='utf-8'))
            self.assertNotIn('thread/resume',(root/'calls').read_text(encoding='utf-8'))
            if case.startswith('workspace'):
                self.assertEqual(pre['jobs'].get(THREAD, {}).get('state'), 'waiting')
                self.assertEqual(pre['jobs'][THREAD]['turn'], FAILED)
            state = step(LATE_CLEAR if case=='sleep' else RESET)
            if case == 'workspace_late':
                # A new window is not permission to send: workspace is still blocked.
                self.assertTrue(state['enabled'])
                self.assertNotIn('turn/start',(root/'calls').read_text(encoding='utf-8'))
                self.assertNotIn('thread/resume',(root/'calls').read_text(encoding='utf-8'))
                state = step(LATE_CLEAR)
            if case in ('normal','weekly','sleep','workspace','workspace_late'):
                self.assertEqual(state['jobs'][THREAD]['state'], 'continued')
            if case=='busy':
                for _ in range(4):
                    state = step(state['jobs'][THREAD]['next']+1)
            else:
                state = step(ts('13:25:00'))
            calls = [json.loads(line) for line in (root/'calls').read_text(encoding='utf-8').splitlines()]
            starts = [tid for _,m,tid in calls if m=='turn/start']
            resumes = [tid for _,m,tid in calls if m=='thread/resume']
            if case == 'workspace_switch':
                self.assertFalse(state['enabled'])
                self.assertIsNone(state['account'])
                self.assertNotIn('schedule', state)
                self.assertFalse(any(clock >= RESET and m.startswith('thread/') for clock, m, _ in calls))
            else:
                self.assertTrue(state['enabled'])
            self.assertFalse(any(m in ('thread/start','thread/fork') for _,m,_ in calls))
            self.assertNotIn(DISTRACTOR,resumes)
            outcome = state['jobs'].get(THREAD,{}).get('state','skipped')
            self.assertEqual(starts, [] if case in SKIP or case=='busy' else [THREAD])
            if case in SKIP:
                self.assertEqual(resumes, [])
            elif case != 'busy':
                self.assertEqual(resumes, [THREAD])
            self.assertEqual(outcome, 'skipped' if case in SKIP else
                             'paused' if case in ('busy', 'lost') else 'continued')
            if case=='busy':
                self.assertEqual(len(resumes),5)
                self.assertEqual(len(state['attempts'][THREAD]),5)
            if os.environ.get('PRINT_REPLAY')=='1':
                print(case, 'enabled=',state['enabled'],'resume=',len(resumes),
                      'simulated_start=',len(starts),'result=',outcome,flush=True)

    def test_child_allowlist(self):
        argv = [sys.executable, '-B', str(HERE), '--worker']
        for windows in (False, True):
            command = subprocess.list2cmdline(argv) if windows else argv
            extra = subprocess.list2cmdline(argv + ['extra']) if windows else argv + ['extra']
            executable = None if windows else sys.executable
            guard = replay_guard('--tick', windows=windows)
            guard('subprocess.Popen', (executable, command))
            with self.assertRaises(AssertionError):
                guard('subprocess.Popen', ('other-program', command))
            with self.assertRaises(AssertionError):
                guard('subprocess.Popen', (executable, extra))
            with self.assertRaises(AssertionError):
                replay_guard('--server', windows=windows)('subprocess.Popen', (executable, command))
            with self.assertRaises(AssertionError):
                guard('socket.connect', ())

    def test_scenarios(self):
        for case in ('workspace', 'workspace_late', 'workspace_cancel', 'workspace_auth',
                     'workspace_context', 'workspace_switch', 'normal', 'weekly', 'sleep',
                     'cancel', 'busy', 'lost'):
            with self.subTest(case=case):
                self.replay(case)


if __name__=='__main__':
    if len(sys.argv)==2 and sys.argv[1] in ('--worker','--tick','--enable','--server'):
        driver(sys.argv[1])
    else:
        unittest.main()
