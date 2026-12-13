"""Benchmark: idle hook cycle cost and scan cost vs inbox size.
Runs the REAL hook-script.sh + scan_inbox.py against a fake Muse runtime
and a stub poller (same harness idea as tests/test_hook.py)."""
import json, os, shutil, subprocess, sys, tempfile, time, statistics

REPO = sys.argv[1]
OWNER = 12345
FAKE_RUNTIME = '''
log() { echo "LOG $1 $2" >> "$HOOK_EVENTS"; }
silent() { echo "SILENT $1" >> "$HOOK_EVENTS"; }
wake() { echo "WAKE $1" >> "$HOOK_EVENTS"; printf '%s\\n' "$2" >> "$HOOK_WAKES"; }
'''
STUB_POLLER = '''
import fcntl, json, os, sys, time
args = sys.argv[1:]
rt = args[args.index('--runtime-dir') + 1]
lock = open(os.path.join(rt, 'poller.lock'), 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
while True:
    with open(os.path.join(rt, 'poller-state.json'), 'w') as f:
        json.dump({'beat_at': time.time(), 'pid': os.getpid()}, f)
    time.sleep(1)
'''
def msg(i, handled=True):
    return {"update_id": i, "received_at": time.time()-3600,
            "message": {"message_id": i, "date": int(time.time()-3600),
                        "from": {"id": OWNER, "is_bot": False},
                        "chat": {"id": OWNER, "type": "private"},
                        "text": "hello %d سلام این یک پیام آزمایشی است" % i}}

def setup(n_inbox):
    tmp = tempfile.mkdtemp()
    bridge = os.path.join(tmp, "bridge")
    shutil.copytree(REPO, bridge, ignore=shutil.ignore_patterns("tests","__pycache__","runtime",".git"))
    rt = os.path.join(bridge, "runtime"); os.makedirs(rt)
    open(os.path.join(bridge,"poller","poller.py"),"w").write(STUB_POLLER)
    json.dump({"chat_id": OWNER}, open(os.path.join(rt,"config.json"),"w"))
    with open(os.path.join(rt,"inbox.jsonl"),"w") as f:
        for i in range(1, n_inbox+1): f.write(json.dumps(msg(i), ensure_ascii=False)+"\n")
    with open(os.path.join(rt,"handled.txt"),"w") as f:
        for i in range(1, n_inbox+1): f.write("%d:%d\n"%(OWNER,i))
    fr = os.path.join(tmp,"runtime.sh"); open(fr,"w").write(FAKE_RUNTIME)
    env = dict(os.environ, HATCH_HOOK_RUNTIME=fr, HOOK_EVENTS=os.path.join(tmp,"ev.log"),
               HOOK_WAKES=os.path.join(tmp,"wk.log"), BRIDGE_DIR=rt, BRIDGE_ROOT=bridge, HOME=tmp)
    hook = os.path.join(bridge,"poller","hook-script.sh")
    # start stub poller via hook (first run), then let it beat
    subprocess.run(["bash",hook],env=env,capture_output=True)
    time.sleep(1.5)
    return tmp, hook, env, rt, bridge

def time_runs(cmd, env, n):
    xs=[]
    for _ in range(n):
        t=time.perf_counter(); subprocess.run(cmd,env=env,capture_output=True); xs.append((time.perf_counter()-t)*1000)
    return xs

def pct(xs,p):
    xs=sorted(xs); k=min(len(xs)-1,int(round(p/100*(len(xs)-1)))); return xs[k]

def summarize(label, xs):
    print("%-44s p50=%6.1f  p95=%6.1f  max=%6.1f ms (n=%d)"%(label,pct(xs,50),pct(xs,95),max(xs),len(xs)))

if __name__=="__main__":
    N=int(sys.argv[2]) if len(sys.argv)>2 else 30
    for n_inbox in (0, 200, 2000, 20000):
        tmp, hook, env, rt, bridge = setup(n_inbox)
        # warm .pyc
        subprocess.run(["bash",hook],env=env,capture_output=True)
        summarize("idle hook run, inbox=%d lines"%n_inbox, time_runs(["bash",hook],env,N))
        shutil.rmtree(tmp, ignore_errors=True)
    # component spawn costs
    summarize("python3 -c pass", time_runs(["python3","-c","pass"],os.environ,N))
    summarize("python3 -c 'import bridge_common'", time_runs(["python3","-c","import bridge_common"],dict(os.environ,PYTHONPATH=os.path.join(REPO,"poller")),N))
    summarize("python3 -c 'import json'+tiny", time_runs(["python3","-c","import json,sys"],os.environ,N))
    summarize("bash -c true", time_runs(["bash","-c","true"],os.environ,N))
