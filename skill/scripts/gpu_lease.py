#!/usr/bin/env python3
"""Rent cloud GPU instances under a time and cost limit, and always give them back.

Every instance has a lease (a JSON file) and its own detached watchdog process, started BEFORE the launch request.
The watchdog saves the registered result folders and terminates the instance when the job ends or the time is up,
even if no agent session is open. See ../SKILL.md. Standard library only.
"""
import argparse, datetime, fcntl, json, os, re, secrets, shlex, subprocess, sys, time
from getpass import getpass
from pathlib import Path
import providers, recipe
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


def save_results(l, seconds, empty_ok=False):
    """Copy every registered folder, then compare checksums. True only if every folder is identical here."""
    until, ok = time.time() + seconds, True
    if not l.get("ip"): return not l["pulls"]
    rsync(l, "gpu_lease_job.*", HOME / f"{l['name']}-job", min(until, time.time() + 60))       # log and exit code of 'job', if any
    for remote, local in l["pulls"]:
        n = ssh(l, f"find {shlex.quote(remote)}/ -type f | wc -l", max(1, min(60, until - time.time()))).stdout.strip()
        if n == "0" and empty_ok: note(l["name"], f"nothing to save in {remote}"); continue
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
for i in $(seq {STOP}); do pgrep -g $p > /dev/null || {{ echo ended; exit; }}; sleep 1; done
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
        if save_results(l, max(60, l["deadline"] - time.time()), empty_ok=code != "0"):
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


# ---------- the user's preferences ----------
PREFS = CONFIG / "prefs.json"


def used(b):
    """Money the budget has spent or promised: closed rentals at their cost, open ones at their maximum. Also the number of open ones."""
    good, bad = leases()
    if bad: die(f"cannot add up the budget, damaged lease file(s): {', '.join(bad)}")
    mine = [l for l in good if l.get("auto") and l["start"] >= b["created"]]
    is_open = [l for l in mine if l["state"] != "closed"]
    return (sum(cost(l) for l in mine if l["state"] == "closed" and l.get("id"))
            + sum(max(cost(l), l["cents"] / 100 * (last_moment(l) - l["start"]) / 3600) for l in is_open)), len(is_open)


def check_budget(type, rental_usd, extra_usd, new=True):
    """Stop unless the user's standing budget covers this. Call it with the budget lock held."""
    try: b = json.loads(PREFS.read_text())
    except FileNotFoundError: b = {}
    except ValueError: die(f"{PREFS} is damaged; set the preferences again with the user", 5)
    if not b.get("total"): die("the preferences say: ask before every launch", 5)
    spent, n = used(b)
    why = ("it ended " + stamp(b["until"]) if time.time() > b["until"] else
           f"{type} is not one of the allowed types ({', '.join(b['types'])})" if b.get("types") and not any(x in type for x in b["types"]) else
           f"this rental can cost ${rental_usd:.2f}, the limit is ${b['per_rental']:.2f}" if rental_usd > b["per_rental"] + 0.005 else
           f"${b['total'] - spent:.2f} is left, this can cost ${extra_usd:.2f}" if spent + extra_usd > b["total"] + 0.005 else
           f"{n} rental(s) already open, the limit is {b['max_open']}" if new and n >= b["max_open"] else None)
    if why: die(f"outside the user's limits: {why}. Ask the user", 5)


class budget_lock:                            # two agents must not spend the same money
    def __enter__(self): self.f = open(HOME / "budget.wlock", "w"); fcntl.flock(self.f, fcntl.LOCK_EX)
    def __exit__(self, *a): self.f.close()


def describe(b):
    if b.get("total"):
        spent, n = used(b); ended = time.time() > b["until"]
        yield "Launching: " + ("the period has ENDED, so ask every time" if ended else "WITHOUT ASKING, inside these limits")
        yield f"  ${b['total']:.2f} in total until {stamp(b['until'])} (${spent:.2f} spent or promised so far), ${b['per_rental']:.2f} per rental, {b['max_open']} at a time ({n} open)"
    else: yield "Launching: ask every time"
    yield "GPU types: " + (", ".join(b.get("types") or []) or "any")
    yield "After the job: " + ("keep the instance until the user has looked, or the time limit" if b.get("after_job") == "keep" else "save the results and terminate")
    yield f"Reserve time if results are not saved at the limit: {b.get('reserve', 0):g} min"
    if b.get("note"): yield "Note: " + b["note"]


def cmd_prefs(a):
    try: b = json.loads(PREFS.read_text())
    except FileNotFoundError: b = {}
    except ValueError: print(f"{PREFS} was damaged, starting again"); b = {}
    asked = [a.ask, a.total, a.days, a.per_rental, a.max_open, a.types, a.after_job, a.reserve_minutes, a.note]
    if all(x in (None, False) for x in asked):
        print("\n".join(describe(b))); return
    if a.ask and (a.total or a.days): die("--ask cannot be combined with --total or --days")
    if any(x is not None and x <= 0 for x in (a.total, a.days, a.per_rental, a.max_open)) or (a.reserve_minutes or 0) < 0: die("limits must be above 0")
    if a.ask:
        for k in ("total", "until", "created"): b.pop(k, None)
    if a.total or a.days:                     # a new total or period starts a new count
        if not (a.total or b.get("total")): die("--days needs --total")
        now = time.time(); b.update(total=a.total or b["total"], created=now, until=now + (a.days or 7) * 86400)
    if a.per_rental: b["per_rental"] = a.per_rental
    if a.max_open: b["max_open"] = a.max_open
    if a.types is not None: b["types"] = [t.strip() for t in a.types.split(",") if t.strip() not in ("", "any")]
    if a.after_job: b["after_job"] = a.after_job
    if a.reserve_minutes is not None: b["reserve"] = a.reserve_minutes
    if a.note is not None: b["note"] = a.note
    if b.get("total"): b["per_rental"] = min(b.get("per_rental") or b["total"], b["total"]); b.setdefault("max_open", 1)
    print("\n".join(describe(b)))
    if not a.confirmed: print("NOT SAVED. Show this to the user; after their yes, run the same command with --confirmed"); return
    CONFIG.mkdir(parents=True, exist_ok=True, mode=0o700); t = PREFS.with_suffix(".tmp"); t.write_text(json.dumps(b, indent=1)); os.replace(t, PREFS); print("SAVED")


def show_types(a, fits, hours=None, usd=None):
    found = sorted(filter(fits, provider(a).types()), key=lambda t: t["cents"])
    for t in found:
        size = f"{t.get('gpus') or '?'}x{t.get('gpu_gb') or '?'}GB {t.get('vcpus') or '?'}cpu {t.get('ram_gb') or '?'}GB-ram {t.get('disk_gb') or '?'}GB-disk {t['arch']}"
        print(f"{t['name']:28} ${t['cents'] / 100:6.2f}/h  {t['about']:32} {size:52}" + (f" {usd * 100 / t['cents']:5.1f}h for ${usd:g} " if usd else f" ${t['cents'] / 100 * hours:.2f} for {hours:g}h " if hours else " ")
              + (", ".join(t["regions"]) or "NO CAPACITY"))
    if not found: print("nothing fits, or no free capacity (see 'types --all')")


def cmd_types(a):
    n = {"min_gpu_gb": a.min_gpu_gb, "gpus": a.gpus, "arch": a.arch}
    show_types(a, lambda t: (t["regions"] or a.all) and a.filter.lower() in (t["name"] + t["about"]).lower() and not misfit(t, n), usd=a.max_usd)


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
    name = f"{a.name}-{secrets.token_hex(2)}"; lease_path(name)
    pulls = [parse_pull(x.replace("{name}", name)) for x in a.pull]
    if a.auto and not pulls: die("--auto needs at least one --pull folder, so results are never lost silently")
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
                 "deadline": now + a.max_hours * 3600, "max_usd": a.max_usd, "pulls": pulls, "finish_after_job": False, "reserve": a.reserve_minutes, "ssh_key": os.path.expanduser(a.ssh_key), "auto": a.auto}
            if a.auto:
                usd = cents / 100 * (a.max_hours + a.reserve_minutes / 60)
                with budget_lock(): lease_path(name).unlink(missing_ok=True); check_budget(a.type, usd, usd); write_lease(l)
            else: write_lease(l)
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
    return wait_ready(l, a.boot_minutes)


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
                print(f"READY {name}  H={host(l)}{'' if l['port'] == 22 else ' port ' + str(l['port'])}  ${l['cents'] / 100:.2f}/h  limit {stamp(l['deadline'])} (${l['cents'] / 100 * (l['deadline'] - l['start'] + l.get('reserve', 0) * 60) / 3600:.2f} at most)"); return l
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


def start_job(l, folder, command, then_finish, force=False):
    name = l["name"]
    if not force:
        r = ssh(l, "if [ -e gpu_lease_job.sh ] && [ ! -e gpu_lease_job.exit ]; then echo busy; else echo free; fi")
        if r.stdout.strip() != "free": die("a job is still running there (--force starts another anyway)" if r.stdout.strip() == "busy" else f"ssh failed: {r.stderr.strip()}")
    start = ("rm -f gpu_lease_job.exit && cat > gpu_lease_job.sh && { setsid nohup bash -c 'trap : TERM; echo $$ > ~/gpu_lease_job.pid; bash ~/gpu_lease_job.sh > ~/gpu_lease_job.log 2>&1; "
             "echo $? > ~/gpu_lease_job.tmp; mv ~/gpu_lease_job.tmp ~/gpu_lease_job.exit' < /dev/null > /dev/null 2>&1 & } && echo started")
    r = ssh(l, start, stdin=f"cd {shlex.quote(folder)} || exit 97\n{command}\n")
    if r.stdout.strip() != "started": die(f"the job did not start: {r.stderr.strip()}")
    change(name, finish_after_job=then_finish)
    if not start_watchdog(name): die("the job runs, but the watchdog does not", 3)
    note(name, "job started" + (", the instance is saved and terminated when it ends" if then_finish else ""))
    print(f"log on the instance: ~/gpu_lease_job.log. To be told when it ends: wait {name}")


def cmd_job(a):
    l = need(a.name)
    if not l.get("ip"): die("the instance has no address yet")
    if a.then_finish and not l["pulls"] and not a.discard: die("no result folder registered: use pull NAME --add REMOTE=LOCAL first, or --discard")
    start_job(l, a.dir, a.command, a.then_finish, a.force)


# ---------- recipes ----------
def load_recipe(a):
    try: return recipe.load(a.recipe, a.variant)
    except recipe.RecipeError as e: die(f"recipe: {e}")


def upload(r, l=None):
    """Copy the project to the instance. Without a lease: only count (files, bytes)."""
    files = size = 0
    if l:
        dirs = sorted({str(Path(r["dir"]) / (to if src.is_dir() else Path(to).parent)) for src, to in r["sources"]} | {r["dir"]}); m = ssh(l, "".join(f"[ ! -L {shlex.quote(d)} ] || rm {shlex.quote(d)}; " for d in dirs) + "mkdir -p " + shlex.join(dirs))      # a link from an earlier copy is in the way
        if m.returncode: die(f"cannot make folders on {l['name']}: {m.stderr.strip()}. The instance is still up", 6)
    for src, to in r["sources"]:
        dst = f"{r['dir']}/{to}" + ("/" if src.is_dir() else ""); cmd = ["rsync", "-a", *recipe.excludes(r, src, to)]
        cmd += ["-z", "--partial", "-e", shlex.join(["ssh", *ssh_opts(l)])] if l else ["-n", "--stats"]
        try: x = subprocess.run([*cmd, f"{src}/" if src.is_dir() else str(src), f"{host(l)}:{dst}" if l else "/nonexistent-gpu-lease/"], text=True, capture_output=True, stdin=subprocess.DEVNULL,
                                timeout=max(1, l["deadline"] - time.time()) if l else 300, env={**os.environ, "LC_ALL": "C"})
        except subprocess.TimeoutExpired: die(f"copying {src} took too long", 6)
        if x.returncode: die(f"copying {src} failed: {x.stderr.strip()[-300:]}" + (f". {l['name']} is still up" if l else ""), 6)
        if not l:
            num = lambda p: int((re.search(p + r": ([\d,]+)", x.stdout) or [0, "0"])[1].replace(",", ""))
            files += num("Number of regular files transferred"); size += num("Total transferred file size")
    return files, size


def warn_links(r):
    bad = recipe.broken_links(r)
    for link, target in bad[:10]: print(f"WARNING: {link} is a link to {target}, which will not exist on the instance. Add it to 'copy', {{from = \"{target}\", to = \"{link}\"}}, or to 'exclude'")
    if len(bad) > 10: print(f"WARNING: and {len(bad) - 10} more such links")
    return bad


def cmd_recipe(a):
    r = load_recipe(a); n = r["needs"]; files, size = upload(r)
    print(f"{r['name']}" + (f", variant {r['variant']}" if r["variant"] else f", variants: {', '.join(r['variants'])}" if r["variants"] else ""))
    print(f"copy: {files} files, {size / 1e9:.2f} GB, from " + ", ".join(str(s) for s, _ in r["sources"]))
    warn_links(r)
    for k in ("env", *recipe.STAGES): print(f"{k}: {r[k].strip()}" if r.get(k) else f"{k}: -")
    print(f"results: {', '.join(r['results'])} -> {r['root'] / recipe.OUT}/NAME/\nhours: {r.get('hours', 'not given')}\nneeds: {', '.join(f'{k} {v}' for k, v in n.items()) or 'not given'}\n\nfree now:")
    show_types(a, lambda t: not misfit(t, n) and t["regions"], r.get("hours"))


def misfit(t, n):
    """Why this type does not suit the recipe, or None. Unknown sizes are let through."""
    return (f"needs {n['min_gpu_gb']} GB of GPU memory, {t['name']} has {t['gpu_gb']}" if t.get("gpu_gb") and t["gpu_gb"] < n.get("min_gpu_gb", 0) else
            f"needs {n['min_disk_gb']} GB of disk, {t['name']} has {t['disk_gb']}" if t.get("disk_gb") and t["disk_gb"] < n.get("min_disk_gb", 0) else
            f"needs {n['gpus']} GPU(s), {t['name']} has {t['gpus']}" if n.get("gpus") and t.get("gpus") not in (None, n["gpus"]) else
            f"needs {n['arch']}, {t['name']} is {t['arch']}" if n.get("arch") and t["arch"] != n["arch"] else
            f"only for types {', '.join(n['types'])}" if n.get("types") and not any(x in t["name"] for x in n["types"]) else None)


def send(r, l, first, keep):
    files, size = upload(r); print(f"copying {files} files, {size / 1e9:.2f} GB"); t = time.time(); upload(r, l); print(f"copied in {time.time() - t:.0f} s")
    start_job(l, r["dir"], recipe.script(r, first), not keep)
    print(f"stages: {' -> '.join(x for x in recipe.STAGES[recipe.STAGES.index(first):] if r.get(x))}. Results come to " + ", ".join(d for _, d in l["pulls"]))


def cmd_up(a):
    r = load_recipe(a); n = r["needs"]; upload(r)                       # every local problem shows before money is spent
    if warn_links(r) and not a.ignore_links: die("nothing was launched. Fix the links above in the recipe, or use --ignore-links if the run does not need them")
    t = next((t for t in provider(a).types() if t["name"] == a.type), None) or die(f"unknown type {a.type}; see 'types --all'")
    if misfit(t, n): die("recipe: " + misfit(t, n))
    a.name = r["name"]; a.image = a.image or n.get("image"); a.filesystem = a.filesystem or n.get("filesystem")
    a.pull = [f"{r['dir']}/{x}={r['root'] / recipe.OUT}/{{name}}/{x}" for x in r["results"]]
    send(r, cmd_launch(a), "setup", a.keep)


def cmd_rerun(a):
    r = load_recipe(a); l = need(a.name)
    if not l.get("ip"): die("the instance has no address yet")
    if ssh(l, "[ -e gpu_lease_job.sh ] && [ ! -e gpu_lease_job.exit ]").returncode == 0: die("a job is still running there")
    have = [p[0] for p in l["pulls"]]; new = [[f"{r['dir']}/{x}", str(r["root"] / recipe.OUT / l["name"] / x)] for x in r["results"] if f"{r['dir']}/{x}" not in have]
    l = change(a.name, pulls=l["pulls"] + new); send(r, l, a.start, a.keep)


def cmd_wait(a):
    need(a.name)
    while True:
        l = read_lease(a.name)
        if l["state"] == "closed": print(f"{a.name} closed: {l['reason']}, about ${cost(l):.2f}. Job log: {HOME / (a.name + '-job')}"); return
        if l.get("ip"):
            r = ssh(l, "cat gpu_lease_job.exit 2>/dev/null && tail -n 15 gpu_lease_job.log")
            ending = l["pulls"] and time.time() >= l["deadline"] - save_time(l)          # the watchdog is saving and will close it
            if r.returncode == 0 and r.stdout.strip() and not ending and (not l.get("finish_after_job") or r.stdout.split()[0] != "0"):
                print("job ended, exit code " + r.stdout + ("" if l.get("finish_after_job") else f"\nThe instance is STILL RUNNING: finish {a.name}")); return
        time.sleep(max(POLL, 1))


def cmd_pull(a):
    l = need(a.name)
    if a.add: l = change(a.name, pulls=l["pulls"] + [p for p in map(parse_pull, a.add) if p not in l["pulls"]]); print("registered:", *(f"{r} -> {d}" for r, d in l["pulls"]), sep="\n  ")
    if not a.no_copy and not save_results(l, a.minutes * 60): sys.exit(2)


def cmd_extend(a):
    l = need(a.name); hours = (l["deadline"] - l["start"]) / 3600 + a.hours; check_money(l["cents"], hours, a.max_usd, l.get("reserve", 0))
    new = {"deadline": l["start"] + hours * 3600, "max_usd": a.max_usd}
    if a.auto:
        if not l.get("auto"): die("the user approved this rental by hand, so only the user can extend it", 5)
        with budget_lock(): check_budget(l["type"], l["cents"] / 100 * (hours + l.get("reserve", 0) / 60), l["cents"] / 100 * a.hours, new=False); l = change(a.name, **new)
    else: l = change(a.name, **new)
    start_watchdog(a.name)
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
        if n in ("setup", "types", "images", "filesystems", "launch", "adopt", "recipe", "up"):
            q.add_argument("--provider", default=E("GPU_LEASE_PROVIDER") or SETTINGS.get("provider") or "lambda_cloud", choices=providers.names())
        return q
    def limits(q, named=True):
        q.add_argument("--max-hours", type=float, required=True); q.add_argument("--max-usd", type=float, required=True, help="the total the user agreed to")
        if named:
            q.add_argument("--name", default="gpu", help="short neutral label"); q.add_argument("--pull", action="append", default=[], metavar="REMOTE=LOCAL", help="result folder to save before terminating (repeatable)")
        q.add_argument("--reserve-minutes", type=float, default=None, help="extra time after the limit, used only if results are not saved yet; counts toward --max-usd")
        q.add_argument("--ssh-key", default="~/.ssh/id_ed25519")
    add("setup", cmd_setup, "store the API key (run by the user, in their own terminal)")
    q = add("types", cmd_types, "prices and free capacity now"); q.add_argument("filter", nargs="?", default=""); q.add_argument("--all", action="store_true", help="also types with no capacity")
    q.add_argument("--min-gpu-gb", type=float, default=0, help="memory of one GPU"); q.add_argument("--gpus", type=int); q.add_argument("--arch", help="x86_64 or arm64")
    q.add_argument("--max-usd", type=float, help="also show how many hours this buys")
    add("images", cmd_images, "machine images"); add("filesystems", cmd_filesystems, "persistent filesystems")
    def renting(q):
        q.add_argument("--auto", action="store_true", help="no OK from the user: allowed only inside the limits in 'prefs'")
        q.add_argument("--region"); q.add_argument("--image", help="family, name or id; default: the provider's own"); q.add_argument("--filesystem")
        q.add_argument("--wait-capacity", type=float, default=0, metavar="MIN"); q.add_argument("--boot-minutes", type=float, default=20)
    q = add("launch", cmd_launch, "start an instance with a time and cost limit, wait until ssh works"); q.add_argument("type"); limits(q); renting(q)
    def from_recipe(q): q.add_argument("recipe", help="gpu-lease.toml, or the folder it is in"); q.add_argument("--variant")
    q = add("recipe", cmd_recipe, "check a recipe and show what it would do, with prices; starts nothing"); from_recipe(q)
    q = add("up", cmd_up, "launch, copy the project, set up, check, run, save, terminate: all from a recipe"); from_recipe(q); q.add_argument("type"); limits(q, False); renting(q)
    q.add_argument("--keep", action="store_true", help="do not terminate after the run")
    q.add_argument("--ignore-links", action="store_true", help="launch although some links will be broken there")
    q = add("rerun", cmd_rerun, "copy the project again and run on an instance that is already up"); from_recipe(q); q.add_argument("name"); q.add_argument("--from", dest="start", choices=recipe.STAGES, default="setup")
    q.add_argument("--keep", action="store_true", help="do not terminate after the run")
    q = add("adopt", cmd_adopt, "put a limit on an instance that was started by hand"); q.add_argument("id"); limits(q)
    q = add("job", cmd_job, "start a detached command on the instance"); q.add_argument("name"); q.add_argument("command"); q.add_argument("--dir", default=".")
    q.add_argument("--then-finish", action="store_true", help="save results and terminate when it ends"); q.add_argument("--discard", action="store_true"); q.add_argument("--force", action="store_true")
    q = add("wait", cmd_wait, "block until the job ends or the lease closes"); q.add_argument("name")
    q = add("pull", cmd_pull, "copy the result folders now and check them"); q.add_argument("name"); q.add_argument("--add", action="append", default=[], metavar="REMOTE=LOCAL")
    q.add_argument("--no-copy", action="store_true", help="only register"); q.add_argument("--minutes", type=float, default=30)
    q = add("extend", cmd_extend, "move the limit; needs the user's OK"); q.add_argument("name"); q.add_argument("--hours", type=float, required=True); q.add_argument("--max-usd", type=float, required=True, help="new total")
    q.add_argument("--auto", action="store_true", help="inside the limits in 'prefs', for rentals started with --auto")
    q = add("prefs", cmd_prefs, "show or change the user's preferences for cloud runs"); q.add_argument("--total", type=float, help="US dollars that may be spent without asking, over all rentals")
    q.add_argument("--days", type=float, help="how long that holds (default 7)"); q.add_argument("--per-rental", type=float); q.add_argument("--max-open", type=int, help="rentals at the same time (default 1)")
    q.add_argument("--ask", action="store_true", help="ask before every launch"); q.add_argument("--types", help="parts of type names, comma-separated: h100,a10; or any"); q.add_argument("--after-job", choices=["terminate", "keep"])
    q.add_argument("--reserve-minutes", type=float, help="default for launch"); q.add_argument("--note", help="anything else, in words"); q.add_argument("--confirmed", action="store_true", help="save; only after the user said yes to exactly this")
    q = add("finish", cmd_finish, "save results, check them, terminate, confirm"); q.add_argument("name"); q.add_argument("--discard", action="store_true", help="terminate without saving")
    q.add_argument("--minutes", type=float, default=30); q.add_argument("--confirm-minutes", type=float, default=10)
    q = add("status", cmd_status, "what is running, cost, time left; restarts dead watchdogs"); q.add_argument("--quiet", action="store_true", help="print only if something is running or wrong")
    a = p.parse_args()
    if a.cmd in ("launch", "adopt", "up") and a.reserve_minutes is None:
        try: a.reserve_minutes = json.loads(PREFS.read_text()).get("reserve", 0)
        except (OSError, ValueError): a.reserve_minutes = 0
    try: a.f(a)
    except ApiError as e: die(str(e))


if __name__ == "__main__": main()
