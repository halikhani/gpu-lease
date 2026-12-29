#!/usr/bin/env python3
"""Rent cloud GPU instances under a time and cost limit, and always give them back.

Every instance has a lease (a JSON file) and its own detached watchdog process, started BEFORE the launch request.
The watchdog saves the registered result folders and terminates the instance when the job ends or the time is up,
even if no agent session is open. See ../SKILL.md. Standard library only.
"""
import argparse, datetime, fcntl, json, os, re, secrets, shlex, subprocess, sys, time
from getpass import getpass
from pathlib import Path
import providers
from providers import ApiError, CONFIG, NAP, NoCapacity

E = os.environ.get
try: SETTINGS = json.loads((CONFIG / "config.json").read_text())      # optional: {"state_dir": "...", "provider": "..."}
except FileNotFoundError: SETTINGS = {}
HOME = Path(E("GPU_LEASE_STATE") or SETTINGS.get("state_dir") or Path.home() / ".local/state/gpu-lease").expanduser()
POLL = float(E("GPU_LEASE_POLL", "60"))              # watchdog loop, seconds
SAVE = float(E("GPU_LEASE_SAVE", "600"))             # time kept free before the deadline for copying results
STOP = int(E("GPU_LEASE_STOP", "60"))         # a job gets this long to end by itself after the stop signal
RATE = float(E("GPU_LEASE_MB_PER_S", "10"))   # assumed copy speed, to decide how early a large copy must start
HOLD = float(E("GPU_LEASE_HOLD", "1800"))            # a failed job keeps its instance this long, so it can be fixed


def cloud(l): return providers.load(l["provider"])


def die(msg, code=1):
    print(f"ERROR: {msg}", file=sys.stderr); sys.exit(code)


def stamp(t=None):
    return datetime.datetime.fromtimestamp(t or time.time()).strftime("%Y-%m-%d %H:%M:%S")


# ---------- leases ----------
def lease_path(name):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,50}", name): die(f"bad name {name!r}: use a-z, 0-9 and -")
    return HOME / f"{name}.json"


def read_lease(name):
    return json.loads(lease_path(name).read_text())


def write_lease(l):
    p = lease_path(l["name"]); t = p.with_suffix(f".tmp{os.getpid()}")
    with open(t, "w") as f: json.dump(l, f, indent=1); f.flush(); os.fsync(f.fileno())
    os.replace(t, p)


def change(name, base=None, **kv):
    """Update a lease under a lock. base: used when the file is unreadable."""
    with open(HOME / f"{name}.wlock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try: l = read_lease(name)
        except (OSError, ValueError):
            if base is None: raise
            l = dict(base)
        l.update(kv); write_lease(l); return l


def need(name):
    try: l = read_lease(name)
    except FileNotFoundError: die(f"no lease called {name}; see 'status'. For an instance started by hand, use 'adopt'.")
    except ValueError: die(f"the lease file {lease_path(name)} is damaged; its watchdog still uses the last good copy")
    if l["state"] == "closed": die(f"{name} is already closed ({l.get('reason')})")
    return l


def leases():
    good, bad = [], []
    for p in sorted(HOME.glob("*.json")):
        try: l = json.loads(p.read_text()); l["name"], l["state"], l["deadline"], l["provider"]; good.append(l)
        except (OSError, ValueError, KeyError, TypeError): bad.append(p.stem)
    return good, bad


def cost(l, now=None):
    end = l.get("closed_at") or now or time.time()
    return max(0, end - l["start"]) / 3600 * l["cents"] / 100


def note(name, msg):
    line = f"{stamp()} [{name}] {msg}"
    print(line, flush=True)
    try:
        with open(HOME / "events.log", "a") as f: f.write(line + "\n")
    except OSError: pass


def close(l, reason):
    l = change(l["name"], base=l, state="closed", closed_at=time.time(), reason=reason)
    note(l["name"], f"CLOSED: {reason}" + (f", {(l['closed_at'] - l['start']) / 3600:.2f} h, about ${cost(l):.2f}" if l.get("id") else ", no instance"))


# ---------- ssh ----------
def ssh_opts(l):
    return ["-i", l["ssh_key"], "-o", f"Port={l.get('port') or 22}", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new", "-o", "ConnectTimeout=10",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]


def host(l): return f"{l.get('user')}@{l.get('ip')}"


def where(i): return {k: i.get(k) for k in ("ip", "port", "user")}


def ssh(l, cmd, timeout=30, stdin=None):
    try:
        return subprocess.run(["ssh", *ssh_opts(l), host(l), cmd], input=stdin or "", text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired: return subprocess.CompletedProcess([], 255, "", "timeout")


def rsync(l, src, dst, until, *extra):
    left = until - time.time()
    if left <= 1: return False, "no time left"
    try:
        Path(dst).mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["rsync", "-a", *extra, "-e", shlex.join(["ssh", *ssh_opts(l)]), f"{host(l)}:{src}", f"{dst}/"],
                           text=True, capture_output=True, timeout=left, stdin=subprocess.DEVNULL)
        return r.returncode == 0, (r.stdout if r.returncode == 0 else r.stderr[-300:]).strip()
    except (subprocess.TimeoutExpired, OSError) as e: return False, type(e).__name__


def save_results(l, seconds):
    """Copy every registered folder, then compare checksums. True only if every folder is identical here."""
    until, ok = time.time() + seconds, True
    if not l.get("ip"): return not l["pulls"]
    rsync(l, "gpu_lease_job.*", HOME / f"{l['name']}-job", min(until, time.time() + 60))       # log and exit code of 'job', if any
    for remote, local in l["pulls"]:
        n = ssh(l, f"find {shlex.quote(remote)}/ -type f | wc -l", max(1, min(60, until - time.time()))).stdout.strip()
        if n == "0": note(l["name"], f"NOT SAVED: {remote} is missing or has no files on the instance"); ok = False; continue
        for dst in (local, str(HOME / "rescue" / l["name"] / remote.strip("/").replace("/", "_"))):   # second place: local disk
            good, msg = rsync(l, remote.rstrip("/") + "/", dst, until, "--partial")
            if good:
                good, msg = rsync(l, remote.rstrip("/") + "/", dst, until, "-nc", "--out-format=%n")
                if good and any(not x.endswith("/") for x in msg.splitlines()): good, msg = False, "files differ (still being written?): " + msg[:200]
            note(l["name"], f"{f'saved and checked, {n} files' if good else 'NOT SAVED'}: {remote} -> {dst}" + ("" if good else f" ({msg})"))
            if good: break
        ok &= good
    return ok


def stop_job(l):
    """Ask a running job to end (SIGTERM), so its files are complete and stop changing; kill it after STOP seconds."""
    r = ssh(l, f"""p=$(cat gpu_lease_job.pid 2>/dev/null)
if [ -z "$p" ] || [ -e gpu_lease_job.exit ] || ! grep -qa gpu_lease_job /proc/$p/cmdline 2>/dev/null; then exit; fi
kill -TERM -- -$p
for i in $(seq {STOP}); do [ -e gpu_lease_job.exit ] && echo ended && exit; sleep 1; done
kill -KILL -- -$p; echo "was killed after {STOP} s" """, STOP + 30)
    if r.stdout.strip(): note(l["name"], f"time is nearly up, stop signal sent: the job {r.stdout.strip()}")


def terminate(l, limit=None):
    """Ask until the instance is really gone. False if that is not confirmed within the limit (seconds)."""
    t0, asked = time.time(), 0
    while limit is None or time.time() - t0 < limit:
        try:
            i = cloud(l).get(l["id"])
            if i is None: return True
            if time.time() - asked > (60 if i["status"] != "terminating" else 300) * min(1, NAP / 10):
                asked = time.time(); cloud(l).terminate(l["id"])
                note(l["name"], f"termination requested (was {i['status']})")
        except ApiError as e: note(l["name"], f"termination not confirmed yet: {e}")
        time.sleep(NAP)
    return False


# ---------- watchdog ----------
def watchdog_alive(name):
    try:
        with open(HOME / f"{name}.lock", "a") as f: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError: return True


def start_watchdog(name):
    if watchdog_alive(name): return True
    with open(HOME / f"{name}.log", "a") as log:
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_watch", name], stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, cwd="/")
    for _ in range(50):
        time.sleep(0.2)
        if watchdog_alive(name): return True
    return False


def watch(name):
    lock = open(HOME / f"{name}.lock", "a")
    for _ in range(20):                       # a liveness test may hold the lock for a moment
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
        except BlockingIOError: time.sleep(0.05)
    else: return
    l, gone, failed_at, told = read_lease(name), 0, None, None
    note(name, f"watchdog started, pid {os.getpid()}, limit {stamp(l['deadline'])}")
    while True:
        try:
            try: l = read_lease(name)
            except (OSError, ValueError) as e: note(name, f"lease file unreadable, using the last good copy ({type(e).__name__})")
            if l["state"] == "closed": return
            (HOME / f"{name}.beat").touch()
            l, gone, failed_at, told, done = watch_once(l, gone, failed_at, told)
            if done: return
        except Exception as e: note(name, f"watchdog: {type(e).__name__}: {e}")    # nothing may stop this loop
        time.sleep(max(1, min(POLL, max(last_moment(l) - time.time(), 5))) if POLL > 5 else POLL)


def watch_once(l, gone, failed_at, told):
    now, name = time.time(), l["name"]
    late = now >= last_moment(l)
    try:
        if not l.get("id"):                   # launch request sent, answer never seen
            i = next((x for x in cloud(l).instances() if x["name"] == name), None)
            if i: l = change(name, base=l, id=i["id"], state="active", **where(i)); note(name, f"found the instance {i['id']}")
            elif late: close(l, "no instance ever appeared"); return l, 0, None, None, True
            return l, 0, None, None, False
        i = cloud(l).get(l["id"])
        gone = gone + 1 if i is None else 0
        if gone >= 3: close(l, "instance is gone (terminated outside this tool)"); return l, gone, None, None, True
        if i and i.get("ip") and where(i) != where(l): l = change(name, base=l, **where(i))
    except ApiError as e: note(name, f"API: {e}")
    if not l.get("id"): return l, gone, failed_at, told, False
    if l["pulls"] and l.get("ip") and not late: early_copy(l)
    if l["pulls"] and not late and now >= l["deadline"] - save_time(l):
        note(name, "time is nearly up, saving results" if now < l["deadline"] else "results are not saved yet, using the reserve time")
        stop_job(l)
        ok = save_results(l, last_moment(l) - time.time())
        try: l = read_lease(name)
        except (OSError, ValueError): pass
        if l["state"] == "closed": return l, gone, None, None, True
        if ok and time.time() >= l["deadline"] - save_time(l): return end(l, "time limit, results saved", gone)
        return l, gone, failed_at, told, False
    if late:
        return end(l, "time limit" + (", RESULTS NOT CONFIRMED SAVED" if l["pulls"] else ", no result folder was registered"), gone)
    if l.get("finish_after_job") and l.get("ip"):
        r = ssh(l, "cat gpu_lease_job.exit 2>/dev/null"); code = r.stdout.strip()
        if r.returncode or not code: return l, gone, None, None, False
        if code != "0":
            failed_at = failed_at or now
            if told != code: note(name, f"job FAILED with exit code {code}; instance kept {HOLD / 60:.0f} min for a fix")
            if now - failed_at < HOLD: return l, gone, failed_at, code, False
        if save_results(l, max(60, l["deadline"] - time.time())):
            r = ssh(l, "cat gpu_lease_job.exit 2>/dev/null")                     # a new job may have started meanwhile
            try: l = read_lease(name)
            except (OSError, ValueError): pass
            if r.stdout.strip() == code and l.get("finish_after_job"): return end(l, f"job ended with exit code {code}, results saved", gone)
    return l, gone, failed_at, told, False


EARLY = {"checked": 0, "size": 0, "done": False, "took": 0}       # one watchdog process has one lease


def save_time(l):
    """How long before the limit the job is stopped and the final copy starts."""
    lease = l["deadline"] - l["start"]
    return max(min(SAVE, 0.2 * lease), min(1.5 * EARLY["took"], 0.5 * lease))


def last_moment(l):
    """The limit, plus the reserve if there is something to save."""
    return l["deadline"] + (l.get("reserve", 0) * 60 if l["pulls"] else 0)


def early_copy(l):
    """Large results: copy most of them while the job still runs, so the final copy is short."""
    if EARLY["done"]: return
    if time.time() - EARLY["checked"] >= 10 * POLL:
        EARLY["checked"] = time.time()
        r = ssh(l, "du -scb -- " + " ".join(shlex.quote(p[0]) for p in l["pulls"]) + " 2>/dev/null | tail -n 1 | cut -f1", 60)
        if r.stdout.strip().isdigit(): EARLY["size"] = int(r.stdout)
    need = min(EARLY["size"] / 1e6 / RATE, 0.5 * (l["deadline"] - l["start"]))
    left = l["deadline"] - save_time(l) - time.time()
    if need > min(60, SAVE / 10) and 0 < left <= need:
        EARLY["done"] = True; t = time.time()
        note(l["name"], f"about {EARLY['size'] / 1e9:.1f} GB of results, copying a first version while the job runs")
        for remote, local in l["pulls"]: rsync(l, remote.rstrip("/") + "/", local, t + left, "--partial")
        EARLY["took"] = time.time() - t


def end(l, reason, gone):
    if l["state"] != "closed":
        terminate(l); close(l, reason)
    return l, gone, None, None, True


# ---------- commands ----------
def provider(a): return providers.load(a.provider)


def cmd_setup(a):
    p = provider(a)
    if not sys.stdin.isatty(): die("run this in your own terminal, so the key is not shown anywhere")
    k = getpass(f"{p.label} API key (not shown): ").strip()
    if not k: die("empty key")
    CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700)
    t = p.key_file.with_suffix(".tmp"); t.unlink(missing_ok=True)
    with os.fdopen(os.open(t, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f: f.write(k + "\n")
    os.replace(t, p.key_file); print(f"Saved in {p.key_file}. The key works: {len(p.instances())} instance(s) running")


def cmd_types(a):
    def fits(t):                              # an unknown size is shown, never hidden
        return ((t["regions"] or a.all) and a.filter.lower() in (t["name"] + t["about"]).lower() and (t.get("gpu_gb") or 1e9) >= a.min_gpu_gb
                and (not a.gpus or t.get("gpus") in (None, a.gpus)) and (not a.arch or t["arch"] == a.arch))
    found = sorted(filter(fits, provider(a).types()), key=lambda t: t["cents"])
    for t in found:
        size = f"{t.get('gpus') or '?'}x{t.get('gpu_gb') or '?'}GB {t.get('vcpus') or '?'}cpu {t.get('ram_gb') or '?'}GB-ram {t.get('disk_gb') or '?'}GB-disk {t['arch']}"
        print(f"{t['name']:28} ${t['cents'] / 100:6.2f}/h  {t['about']:32} {size:52}" + (f" {a.max_usd * 100 / t['cents']:5.1f}h for ${a.max_usd:g} " if a.max_usd else " ") + (", ".join(t["regions"]) or "NO CAPACITY"))
    if not found: print("nothing fits" + ("" if a.all else "; --all also shows types with no free capacity"))


def cmd_images(a):
    seen = {}
    for i in provider(a).images(): seen.setdefault((i["family"], i["name"], i["version"], i["arch"]), []).append(i["region"])
    for k, r in sorted(seen.items()): print(f"{k[0]:32} {k[1]:36} {k[2]:12} {k[3]:7} {len(r)} regions")


def cmd_filesystems(a):
    for f in provider(a).filesystems(): print(f"{f['name']:24} {f['region']:14} {f['gb']:8.1f} GB  {f['mount']}  {'in use' if f['in_use'] else ''}")


def parse_pull(s):
    r, _, d = s.partition("=")
    if not r or not d or r.startswith("~"): die(f"--pull {s!r}: write REMOTE=LOCAL; REMOTE is a folder, relative to the remote home")
    return [r, os.path.abspath(os.path.expanduser(d))]


def check_money(cents, hours, usd, reserve=0):
    hours += reserve / 60
    if hours <= 0: die("--max-hours must be above 0")
    if cents / 100 * hours > usd + 0.005: die(f"{hours} h at ${cents / 100:.2f}/h is ${cents / 100 * hours:.2f}, above --max-usd {usd}")


def pick(a):
    """The type, and the regions with capacity that fit."""
    t = next((t for t in provider(a).types() if t["name"] == a.type), None) or die(f"unknown type {a.type}; see 'types --all'")
    return t, [r for r in t["regions"] if a.region in (None, r)]


def cmd_launch(a):
    p = provider(a); t, regions = pick(a); cents = t["cents"]; check_money(cents, a.max_hours, a.max_usd, a.reserve_minutes)
    pulls = [parse_pull(x) for x in a.pull]
    name = f"{a.name}-{secrets.token_hex(2)}"; lease_path(name)
    if a.filesystem:
        fs = next((f for f in p.filesystems() if f["name"] == a.filesystem), None) or die(f"no filesystem {a.filesystem}")
        if a.region and a.region != fs["region"]: die(f"filesystem {a.filesystem} is in {fs['region']}")
        a.region = fs["region"]; regions = [r for r in regions if r == a.region]
    images = None
    if a.image:
        images = {}
        for i in sorted(p.images(), key=lambda i: i["updated"]):          # the newest one wins
            if a.image in (i["family"], i["name"], i["id"]) and i["arch"] == t["arch"]: images[i["region"]] = i["id"]
        if not images: die(f"no {t['arch']} image {a.image}; see 'images'")
    fit = lambda rs: [r for r in rs if images is None or r in images]
    regions = fit(regions); give_up = time.time() + a.wait_capacity * 60
    key = p.ssh_key(" ".join(Path(a.ssh_key + ".pub").expanduser().read_text().split()[:2]))
    l = None
    while l is None:
        for region in regions:
            now = time.time()
            l = {"name": name, "provider": p.name, "id": None, "ip": None, "state": "launching", "type": a.type, "region": region, "cents": cents, "start": now,
                 "deadline": now + a.max_hours * 3600, "max_usd": a.max_usd, "pulls": pulls, "finish_after_job": False, "reserve": a.reserve_minutes, "ssh_key": os.path.expanduser(a.ssh_key)}
            write_lease(l)
            if not start_watchdog(name): close(l, "watchdog did not start"); die("the watchdog did not start, so nothing was launched")
            try:
                iid = p.launch(name, a.type, region, key, images and images[region], a.filesystem, stamp(l["deadline"]))
                l = change(name, base=l, id=iid, state="active"); note(name, f"launched {a.type} in {region}, id {iid}, limit {stamp(l['deadline'])}"); break
            except NoCapacity: print(f"no capacity in {region}"); l = None; time.sleep(1.3 * NAP)
            except ApiError as e:
                if e.unsure: l = settle(l, e); break
                close(l, f"launch refused: {e}"); die(f"launch refused: {e}")
        if l is None:
            if time.time() >= give_up:
                if lease_path(name).exists(): close(read_lease(name), "no capacity")
                die(f"no capacity for {a.type}" + (f" in {a.region}" if a.region else "") + "; nothing was launched", 4)
            time.sleep(3 * NAP); regions = fit(pick(a)[1])
    if not pulls: print("WARNING: no --pull folder: nothing is saved at the time limit. Add one with: pull NAME --add REMOTE=LOCAL")
    wait_ready(l, a.boot_minutes)


def settle(l, e):
    """The launch request got no clear answer. Look for the instance by name instead of asking again."""
    note(l["name"], f"no clear answer to the launch request ({e}); looking for the instance")
    for _ in range(12):
        time.sleep(NAP)
        try: i = next((x for x in cloud(l).instances() if x["name"] == l["name"]), None)
        except ApiError: continue
        if i: note(l["name"], f"it was launched, id {i['id']}"); return change(l["name"], base=l, id=i["id"], state="active", **where(i))
    die(f"UNSURE whether {l['name']} was launched. Do NOT launch again now. Its watchdog keeps looking and will terminate it at {stamp(l['deadline'])}; check 'status'.", 3)


def wait_ready(l, minutes):
    until, name = time.time() + minutes * 60, l["name"]
    while time.time() < until:
        try: i = cloud(l).get(l["id"])
        except ApiError as e: print(e); i = None
        if i and i.get("ip") and i["status"] == "active":
            if where(l) != where(i) or not l.get("ready"):
                l = change(name, base=l, ready=True, **where(i))
                subprocess.run(["ssh-keygen", "-R", i["ip"] if i["port"] == 22 else f"[{i['ip']}]:{i['port']}"], capture_output=True)   # addresses are reused; the old host key is void
            if ssh(l, "true").returncode == 0:
                print(f"READY {name}  H={host(l)}{'' if l['port'] == 22 else ' port ' + str(l['port'])}  ${l['cents'] / 100:.2f}/h  limit {stamp(l['deadline'])} (${l['cents'] / 100 * (l['deadline'] - l['start'] + l.get('reserve', 0) * 60) / 3600:.2f} at most)"); return
        time.sleep(NAP)
    die(f"{name} is not reachable after {minutes} min. It is still billed: look at 'status', then 'finish {name} --discard'.", 3)


def cmd_adopt(a):
    p = provider(a); i = p.get(a.id) or die(f"no running instance {a.id}")
    if any(l.get("id") == a.id and l["provider"] == p.name and l["state"] != "closed" for l in leases()[0]): die("this instance already has a lease")
    cents = i["cents"]; check_money(cents, a.max_hours, a.max_usd, a.reserve_minutes); now = time.time()
    l = {"name": f"{a.name}-{secrets.token_hex(2)}", "provider": p.name, "id": a.id, **where(i), "state": "active", "type": i["type"], "region": i["region"],
         "cents": cents, "start": now, "deadline": now + a.max_hours * 3600, "max_usd": a.max_usd, "pulls": [parse_pull(p) for p in a.pull],
         "finish_after_job": False, "reserve": a.reserve_minutes, "ssh_key": os.path.expanduser(a.ssh_key), "adopted": True}
    write_lease(l)
    if not start_watchdog(l["name"]): die("the lease is written but the watchdog did not start", 3)
    note(l["name"], f"adopted {a.id}, limit {stamp(l['deadline'])} (cost counts from now)")


def cmd_job(a):
    l = need(a.name)
    if not l.get("ip"): die("the instance has no address yet")
    if a.then_finish and not l["pulls"] and not a.discard: die("no result folder registered: use pull NAME --add REMOTE=LOCAL first, or --discard")
    if not a.force:
        r = ssh(l, "if [ -e gpu_lease_job.sh ] && [ ! -e gpu_lease_job.exit ]; then echo busy; else echo free; fi")
        if r.stdout.strip() != "free": die("a job is still running there (--force starts another anyway)" if r.stdout.strip() == "busy" else f"ssh failed: {r.stderr.strip()}")
    start = ("rm -f gpu_lease_job.exit && cat > gpu_lease_job.sh && { setsid nohup bash -c 'trap : TERM; echo $$ > ~/gpu_lease_job.pid; bash ~/gpu_lease_job.sh > ~/gpu_lease_job.log 2>&1; echo $? > ~/gpu_lease_job.tmp; mv ~/gpu_lease_job.tmp ~/gpu_lease_job.exit' "
             "< /dev/null > /dev/null 2>&1 & } && echo started")
    r = ssh(l, start, stdin=f"cd {shlex.quote(a.dir)} || exit 97\n{a.command}\n")
    if r.stdout.strip() != "started": die(f"the job did not start: {r.stderr.strip()}")
    change(a.name, finish_after_job=a.then_finish)
    if not start_watchdog(a.name): die("the job runs, but the watchdog does not", 3)
    note(a.name, "job started" + (", the instance is saved and terminated when it ends" if a.then_finish else ""))
    print(f"log on the instance: ~/gpu_lease_job.log. To be told when it ends: wait {a.name}")


def cmd_wait(a):
    need(a.name)
    while True:
        l = read_lease(a.name)
        if l["state"] == "closed": print(f"{a.name} closed: {l['reason']}, about ${cost(l):.2f}. Job log: {HOME / (a.name + '-job')}"); return
        if l.get("ip"):
            r = ssh(l, "cat gpu_lease_job.exit 2>/dev/null && tail -n 15 gpu_lease_job.log")
            if r.returncode == 0 and r.stdout.strip() and (not l.get("finish_after_job") or r.stdout.split()[0] != "0"):
                print("job ended, exit code " + r.stdout + ("" if l.get("finish_after_job") else f"\nThe instance is STILL RUNNING: finish {a.name}")); return
        time.sleep(max(POLL, 1))


def cmd_pull(a):
    l = need(a.name)
    if a.add: l = change(a.name, pulls=l["pulls"] + [p for p in map(parse_pull, a.add) if p not in l["pulls"]]); print("registered:", *(f"{r} -> {d}" for r, d in l["pulls"]), sep="\n  ")
    if not a.no_copy and not save_results(l, a.minutes * 60): sys.exit(2)


def cmd_extend(a):
    l = need(a.name); hours = (l["deadline"] - l["start"]) / 3600 + a.hours; check_money(l["cents"], hours, a.max_usd, l.get("reserve", 0))
    l = change(a.name, deadline=l["start"] + hours * 3600, max_usd=a.max_usd); start_watchdog(a.name)
    note(a.name, f"limit is now {stamp(l['deadline'])}, at most ${l['cents'] / 100 * (hours + l.get('reserve', 0) / 60):.2f} in total")


def cmd_finish(a):
    l = need(a.name)
    if not l.get("id"): die("the launch is not settled yet; see 'status'", 3)
    if not a.discard:
        if not l["pulls"]: die("no result folder registered, NOT terminated. Use pull NAME --add REMOTE=LOCAL, or --discard if nothing is worth keeping")
        if not save_results(l, a.minutes * 60): die(f"results are not safe, NOT terminated; still billed until {stamp(l['deadline'])}. Fix it, or use --discard", 2)
    if not terminate(l, a.confirm_minutes * 60):
        change(a.name, deadline=min(time.time(), l["deadline"]), pulls=[])
        ok = start_watchdog(a.name)
        die(f"TERMINATION NOT CONFIRMED, {a.name} may still be billed. " + ("Its watchdog keeps trying. " if ok else "") + "Tell the user to check " + cloud(l).console, 3)
    if read_lease(a.name)["state"] != "closed": close(l, "finished" + (", nothing saved (--discard)" if a.discard else ", results saved"))


def cmd_status(a):
    good, bad = leases(); now, trouble = time.time(), False
    active = [l for l in good if l["state"] != "closed"]
    live, unknown, asked = {}, set(), 0
    for n in providers.names():               # every provider in use: it has a key, or a lease
        if not providers.load(n).key_file.exists() and all(l["provider"] != n for l in active): continue
        asked += 1
        try: live.update({(n, i["id"]): i for i in providers.load(n).instances()})
        except ApiError as e: unknown.add(n); trouble = True; print(f"{n}: API not reachable, leases only: {e}")
    for l in active:
        ok = start_watchdog(l["name"]); trouble |= not ok; k = (l["provider"], l.get("id"))
        st = "?" if l["provider"] in unknown else live[k]["status"] if k in live else "NOT FOUND" if l.get("id") else "launch not settled"
        beat = HOME / f"{l['name']}.beat"; age = (now - beat.stat().st_mtime) / 60 if beat.exists() else 0
        print(f"{l['name']}: {st}, {l['provider']} {l['type']}, {host(l)}, ${cost(l):.2f} so far, {(l['deadline'] - now) / 3600:.2f} h left (until {stamp(l['deadline'])}), "
              f"{'ends after the job' if l.get('finish_after_job') else 'ends at the limit or with finish'}, {len(l['pulls'])} result folder(s), watchdog {'ok' if ok else 'NOT RUNNING'}"
              + (f", last check {age:.0f} min ago" if age > 5 else ""))
    known = {(l["provider"], l.get("id")) for l in active} | {(l["provider"], l["id"]) for l in good if l.get("id") and now - (l.get("closed_at") or 0) < 600}
    for (n, iid), i in live.items():
        if (n, iid) not in known and i["name"] not in {l["name"] for l in active}:
            trouble = True
            print(f"NO LEASE: {n} {iid} {i['name']} {i['type']} {i['status']} ${i['cents'] / 100:.2f}/h, billed with no time limit. Ask the user; 'adopt' gives it one.")
    for n in bad: trouble = True; print(f"DAMAGED lease file: {HOME / (n + '.json')} (watchdog {'still running with its last copy' if watchdog_alive(n) else 'NOT RUNNING'})")
    if not a.quiet:
        if not asked: trouble = True; print("CANNOT TELL what is running: no API key is saved. The user must run 'setup' in their own terminal")
        elif not active and not trouble: print("no instances running")
        for l in sorted((l for l in good if l["state"] == "closed" and l.get("id")), key=lambda l: -l["closed_at"])[:3]: print(f"closed {stamp(l['closed_at'])}: {l['name']}, {l['provider']} {l['type']}, about ${cost(l):.2f}, {l['reason']}")
    sys.exit(3 if trouble else 0)


def main():
    os.umask(0o077); HOME.mkdir(parents=True, exist_ok=True)
    if len(sys.argv) == 3 and sys.argv[1] == "_watch": return watch(sys.argv[2])
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); s = p.add_subparsers(dest="cmd", required=True)
    def add(n, f, h):
        q = s.add_parser(n, help=h, description=h); q.set_defaults(f=f)
        if n in ("setup", "types", "images", "filesystems", "launch", "adopt"):
            q.add_argument("--provider", default=E("GPU_LEASE_PROVIDER") or SETTINGS.get("provider") or "lambda_cloud", choices=providers.names())
        return q
    def limits(q):
        q.add_argument("--max-hours", type=float, required=True); q.add_argument("--max-usd", type=float, required=True, help="the total the user agreed to")
        q.add_argument("--name", default="gpu", help="short neutral label"); q.add_argument("--pull", action="append", default=[], metavar="REMOTE=LOCAL", help="result folder to save before terminating (repeatable)")
        q.add_argument("--reserve-minutes", type=float, default=0, help="extra time after the limit, used only if results are not saved yet; counts toward --max-usd")
        q.add_argument("--ssh-key", default="~/.ssh/id_ed25519")
    add("setup", cmd_setup, "store the API key (run by the user, in their own terminal)")
    q = add("types", cmd_types, "prices and free capacity now"); q.add_argument("filter", nargs="?", default=""); q.add_argument("--all", action="store_true", help="also types with no capacity")
    q.add_argument("--min-gpu-gb", type=float, default=0, help="memory of one GPU"); q.add_argument("--gpus", type=int); q.add_argument("--arch", help="x86_64 or arm64")
    q.add_argument("--max-usd", type=float, help="also show how many hours this buys")
    add("images", cmd_images, "machine images"); add("filesystems", cmd_filesystems, "persistent filesystems")
    q = add("launch", cmd_launch, "start an instance with a time and cost limit, wait until ssh works"); q.add_argument("type"); limits(q)
    q.add_argument("--region"); q.add_argument("--image", help="family, name or id; default: the provider's own"); q.add_argument("--filesystem")
    q.add_argument("--wait-capacity", type=float, default=0, metavar="MIN"); q.add_argument("--boot-minutes", type=float, default=20)
    q = add("adopt", cmd_adopt, "put a limit on an instance that was started by hand"); q.add_argument("id"); limits(q)
    q = add("job", cmd_job, "start a detached command on the instance"); q.add_argument("name"); q.add_argument("command"); q.add_argument("--dir", default=".")
    q.add_argument("--then-finish", action="store_true", help="save results and terminate when it ends"); q.add_argument("--discard", action="store_true"); q.add_argument("--force", action="store_true")
    q = add("wait", cmd_wait, "block until the job ends or the lease closes"); q.add_argument("name")
    q = add("pull", cmd_pull, "copy the result folders now and check them"); q.add_argument("name"); q.add_argument("--add", action="append", default=[], metavar="REMOTE=LOCAL")
    q.add_argument("--no-copy", action="store_true", help="only register"); q.add_argument("--minutes", type=float, default=30)
    q = add("extend", cmd_extend, "move the limit; needs the user's OK"); q.add_argument("name"); q.add_argument("--hours", type=float, required=True); q.add_argument("--max-usd", type=float, required=True, help="new total")
    q = add("finish", cmd_finish, "save results, check them, terminate, confirm"); q.add_argument("name"); q.add_argument("--discard", action="store_true", help="terminate without saving")
    q.add_argument("--minutes", type=float, default=30); q.add_argument("--confirm-minutes", type=float, default=10)
    q = add("status", cmd_status, "what is running, cost, time left; restarts dead watchdogs"); q.add_argument("--quiet", action="store_true", help="print only if something is running or wrong")
    a = p.parse_args()
    try: a.f(a)
    except ApiError as e: die(str(e))


if __name__ == "__main__": main()
