"""h2bench series, paired per scenario, for a machine that is never quiet. The three builds run one
scenario back to back, the order going through all six permutations. A block starts only when at most
<start cores> are busy; once finished it always counts, whatever load or result. Resumable: finished
blocks are files, a second start goes on after them. Fixed before any result was looked at: the
number of blocks, all of them evaluated, build against build within the block.
Usage: series.py <blocks per scenario> <max hours> <start cores> [extra h2bench args]"""
import ctypes, json, os, subprocess, sys, time
from ctypes import wintypes
k = ctypes.WinDLL("kernel32", use_last_error=True)
HERE = os.path.dirname(os.path.abspath(__file__)); N = os.cpu_count()
ARMS = ["base", "on", "off"]; SCEN = ["frames", "hpack", "requests", "control", "throughput", "upload"]
rounds, hours, quiet, extra = int(sys.argv[1]), float(sys.argv[2]), float(sys.argv[3]), sys.argv[4:]
out = os.path.join(HERE, "out3" if not extra else "smoke3"); os.makedirs(out, exist_ok=True)
def ft(f): return ((f.dwHighDateTime << 32) | f.dwLowDateTime) / 1e7
def system():
    i, ke, u = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
    assert k.GetSystemTimes(ctypes.byref(i), ctypes.byref(ke), ctypes.byref(u)); return ft(ke) + ft(u) - ft(i)
def proc(h):
    f = [wintypes.FILETIME() for _ in range(4)]
    assert k.GetProcessTimes(wintypes.HANDLE(h), *[ctypes.byref(x) for x in f]); return ft(f[2]) + ft(f[3])
def busy(sec):
    a, t = system(), time.monotonic(); time.sleep(sec); return (system() - a) / (time.monotonic() - t)
def log(m): print(time.strftime("%H:%M:%S"), m, flush=True)
k.SetThreadExecutionState(0x80000001)          # no standby while this runs
end = time.monotonic() + hours * 3600
PERM = [p for i in range(3) for p in (lambda c: (tuple(c), (c[0], c[2], c[1])))(ARMS[i:] + ARMS[:i])]
for n in range(rounds):
    for s in SCEN:
        f = f"{out}/{s}-{n:02d}.json"
        if os.path.exists(f): continue
        waited = 0
        while (b := busy(5)) > quiet:
            waited += 5
            if waited % 900 == 0: log(f"waiting to start, {b:.1f} cores busy, {waited // 60} min")
            if time.monotonic() > end: log("time is up"); sys.exit(3)
        order = PERM[n % 6]; idle = [b]; runs = []
        for arm in order:
            a, t = system(), time.monotonic()
            p = subprocess.Popen(["dotnet", f"{HERE}/{arm}/h2/tests/h2bench/bin/Release/net11.0/h2bench.dll", s, *extra],
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            text = p.communicate()[0].decode("utf-8", "replace"); w = time.monotonic() - t; own = proc(int(p._handle))
            runs.append(dict(arm=arm, rc=p.returncode, own=own / w, foreign=(system() - a - own) / w, text=text)); idle.append(busy(2))
        json.dump(dict(scen=s, block=n, order=order, idle=idle, runs=runs), open(f + ".tmp", "w")); os.replace(f + ".tmp", f)
        bad = [x["arm"] for x in runs if x["rc"]]
        log(f"{n + 1}/{rounds} {s} {'>'.join(order)}: other load {' '.join('%.1f' % x['foreign'] for x in runs)}" + (f" FAILED {bad}" if bad else ""))
log("done")
