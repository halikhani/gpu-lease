"""Runs the real tool against a fake Lambda API and a fake ssh; needs rsync and bash. Usage: python3 tests/test_gpu_lease.py"""
import json, os, shutil, subprocess, sys, tempfile, threading, time, traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
HERE = Path(__file__).resolve().parent; TOOL = str(HERE.parent / "skill/scripts/gpu_lease.py"); TMP = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
IT = {"name": "gpu_1x_x", "description": "1x X", "gpu_description": "X", "price_cents_per_hour": 400, "architecture": "x86_64"}
class Sim:
    def __init__(s, **kv):
        s.inst, s.launches, s.terms, s.mode, s.keys = {}, 0, 0, kv, []
        s.d = Path(tempfile.mkdtemp(dir=TMP.name)); s.remote = s.d / "remote"; s.remote.mkdir(); (s.remote / "res").mkdir(); (s.remote / "res/a.txt").write_text("data")
        (s.d / "lambda_cloud.key").write_text("SECRETKEY\n"); os.chmod(s.d / "lambda_cloud.key", 0o600)
        (s.d / "id").write_text("x"); (s.d / "id.pub").write_text("ssh-ed25519 AAAA me@host\n")
        class H(BaseHTTPRequestHandler):
            def log_message(*a): pass
            def out(h, code, o):
                b = json.dumps(o).encode(); h.send_response(code); h.send_header("Content-Length", str(len(b))); h.end_headers()
                try: h.wfile.write(b)
                except BrokenPipeError: pass          # the launch_timeout test hangs up on purpose
            def err(h, c, code): h.out(c, {"error": {"code": code, "message": "m"}})
            def do_GET(h):
                assert h.headers["Authorization"] == "Bearer SECRETKEY"
                p = h.path.split("?")[0].replace("/api/v1", "")
                if p == "/instances": h.out(200, {"data": list(s.inst.values()), "page_token": None})
                elif p.startswith("/instances/"):
                    i = s.inst.get(p.split("/")[-1]); h.out(200, {"data": i}) if i else h.err(404, "global/object-does-not-exist")
                elif p == "/instance-types": h.out(200, {"data": {"gpu_1x_x": {"instance_type": IT, "regions_with_capacity_available": [{"name": "r1"}, {"name": "r2"}]}}})
                elif p == "/images": h.out(200, {"data": [{"id": f"{r}-{v}", "family": "f22", "name": f"n{v}", "version": v, "architecture": "x86_64", "updated_time": f"2026-0{v}-01", "region": {"name": r}} for r in ("r1", "r2") for v in "132"]})
                elif p == "/ssh-keys": h.out(200, {"data": s.keys})
                else: h.err(404, "x")
            def do_POST(h):
                b = json.loads(h.rfile.read(int(h.headers["Content-Length"])))
                if h.path.endswith("/ssh-keys"): s.keys.append(dict(b, id="k")); return h.out(200, {"data": b})
                if h.path.endswith("/launch"):
                    s.launches += 1; s.req = b
                    if s.mode.get("nocap", 0) >= s.launches: return h.err(400, "instance-operations/launch/insufficient-capacity")
                    s.add(f"i{s.launches}", b["name"])
                    if s.mode.get("launch_timeout"): time.sleep(4)
                    return h.out(200, {"data": {"instance_ids": [f"i{s.launches}"]}})
                s.terms += 1
                if s.terms > s.mode.get("stubborn", 0):
                    for i in b["instance_ids"]: s.inst[i]["status"] = "terminated"
                h.out(200, {"data": {"terminated_instances": []}})
        s.srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=s.srv.serve_forever, daemon=True).start()
        s.env = dict(os.environ, PATH=f"{HERE}/bin:" + os.environ["PATH"], GPU_LEASE_LAMBDA_API=f"http://127.0.0.1:{s.srv.server_port}", GPU_LEASE_CONFIG=str(s.d),
                     GPU_LEASE_STATE=str(s.d / "state"), GPU_LEASE_POLL="0.5", GPU_LEASE_NAP="0.2", GPU_LEASE_SAVE="3", GPU_LEASE_HOLD="3", GPU_LEASE_STOP="1", GPU_LEASE_HTTP_TIMEOUT="2", FAKE_REMOTE=str(s.remote), PYTHONDONTWRITEBYTECODE="1")
    def add(s, i, name): s.inst[i] = {"id": i, "name": name, "ip": "192.0.2.1", "status": "active", "region": {"name": "r1"}, "instance_type": IT}
    def run(s, *a): return subprocess.run([sys.executable, getattr(s, "tool", TOOL), *a], env=s.env, text=True, capture_output=True, timeout=60)
    def launch(s, sec=3600, pull=True, extra=()):
        r = s.run("launch", "gpu_1x_x", "--max-hours", str(sec / 3600), "--max-usd", "9", "--ssh-key", str(s.d / "id"), *(["--pull", f"res={s.d}/out"] if pull else []), *extra)
        s.name = next((l["name"] for l in s.leases()), None); return r
    def leases(s): return [json.loads(p.read_text()) for p in (s.d / "state").glob("*.json")]
    def up(s): return [i for i in s.inst.values() if i["status"] != "terminated"]
    def until(s, f, t=25):
        e = time.time() + t
        while time.time() < e:
            if f(): return True
            time.sleep(0.2)
        return False
    def closed(s): return s.until(lambda: s.leases()[0]["state"] == "closed")
def normal():
    s = Sim(); r = s.launch(); assert r.returncode == 0 and "READY" in r.stdout, r
    assert s.run("finish", s.name).returncode == 0; assert not s.up() and (s.d / "out/a.txt").read_text() == "data"; assert s.leases()[0]["state"] == "closed"
def deadline_after_shell_exit():
    s = Sim(); s.launch(sec=8); assert s.up(); assert s.closed(); assert not s.up() and (s.d / "out/a.txt").exists()
def deadline_pull_broken():
    s = Sim(); s.launch(sec=8); (s.remote / "DOWN").touch(); assert s.closed(); assert not s.up() and "NOT CONFIRMED SAVED" in s.leases()[0]["reason"]
def launch_timeout():
    s = Sim(launch_timeout=1); r = s.launch(); assert r.returncode == 0, r; assert s.launches == 1 and len(s.up()) == 1; s.run("finish", s.name); assert not s.up()
def no_capacity():
    s = Sim(nocap=99); r = s.launch(); assert r.returncode == 4, r; assert not s.inst and s.closed()
def second_region():
    s = Sim(nocap=1); assert s.launch().returncode == 0 and s.launches == 2; s.run("finish", s.name); assert not s.up()
def stubborn():
    s = Sim(stubborn=2); s.launch(); r = s.run("finish", s.name, "--confirm-minutes", "0.01"); assert r.returncode == 3 and "NOT CONFIRMED" in r.stderr, r
    assert s.closed() and not s.up() and s.terms >= 3
def finish_pull_fails():
    s = Sim(); s.launch(); (s.remote / "DOWN").touch(); r = s.run("finish", s.name); assert r.returncode == 2 and s.up(), r
    assert s.run("finish", s.name, "--discard").returncode == 0 and not s.up()
def local_folder_broken():
    s = Sim(); (s.d / "out").write_text("a file, not a folder"); s.launch(); r = s.run("finish", s.name); assert r.returncode == 0, r
    assert list((s.d / "state/rescue").rglob("a.txt")) and not s.up()
def damaged_lease():
    s = Sim(); s.launch(sec=8); p = next((s.d / "state").glob("*.json")); p.write_text(""); r = s.run("status"); assert "DAMAGED" in r.stdout, r
    assert s.until(lambda: not s.up()); assert s.closed()
def unleased():
    s = Sim(); s.add("other", "mine"); r = s.run("finish", "other"); assert r.returncode == 1 and s.terms == 0; assert "NO LEASE" in s.run("status").stdout
    r = s.run("adopt", "other", "--max-hours", "0.0015", "--max-usd", "1"); assert r.returncode == 0, r; assert s.closed() and not s.up()
def job_ok():
    s = Sim(); s.launch(); r = s.run("job", s.name, "sleep 1; echo hi > b.txt", "--dir", "res", "--then-finish"); assert r.returncode == 0, r
    w = s.run("wait", s.name); assert "closed" in w.stdout, w; assert not s.up() and (s.d / "out/b.txt").exists() and (s.d / f"state/{s.name}-job/gpu_lease_job.log").exists()
def job_fails_then_held():
    s = Sim(); s.launch(); s.run("job", s.name, "exit 5", "--then-finish"); w = s.run("wait", s.name); assert "exit code 5" in w.stdout and s.up(), w
    assert s.closed() and not s.up()
def watchdog_killed():
    s = Sim(); s.launch(); import signal
    pid = int((s.d / f"state/{s.name}.log").read_text().split("pid ")[1].split(",")[0]); os.kill(pid, signal.SIGKILL); time.sleep(.3)
    assert "watchdog ok" in s.run("status").stdout; assert (s.d / f"state/{s.name}.log").read_text().count("watchdog started") == 2; s.run("finish", s.name); assert not s.up()
def money():
    s = Sim(); r = s.run("launch", "gpu_1x_x", "--max-hours", "3", "--max-usd", "11", "--ssh-key", str(s.d / "id")); assert r.returncode == 1 and s.launches == 0
    s.launch(); r = s.run("extend", s.name, "--hours", "5", "--max-usd", "10"); assert r.returncode == 1; assert s.run("extend", s.name, "--hours", "1", "--max-usd", "10").returncode == 0; s.run("finish", s.name); assert not s.up()
def extend_moves_limit():
    s = Sim(); s.launch(sec=10); s.run("extend", s.name, "--hours", "0.004", "--max-usd", "9"); time.sleep(9); assert s.up(); assert s.closed() and not s.up()
def ended_outside():
    s = Sim(); s.launch(); s.inst.clear(); assert s.closed() and "outside" in s.leases()[0]["reason"]
def empty_finish():
    s = Sim(); s.launch(); (s.remote / "res/a.txt").unlink(); r = s.run("finish", s.name); assert r.returncode == 2 and s.up(), r
    (s.remote / "res").rmdir(); assert s.run("finish", s.name).returncode == 2 and s.up(); s.run("finish", s.name, "--discard"); assert not s.up()
def empty_then_finish():
    s = Sim(); s.launch(sec=14); s.run("job", s.name, "rm res/a.txt", "--then-finish"); time.sleep(4); assert s.up(); assert s.closed() and not s.up() and "NOT CONFIRMED" in s.leases()[0]["reason"]
def image():
    s = Sim(); a = ["launch", "gpu_1x_x", "--max-hours", "1", "--max-usd", "9", "--ssh-key", str(s.d / "id"), "--region", "r2", "--image"]
    assert s.run(*a, "nope").returncode == 1 and s.launches == 0; r = s.run(*a, "f22"); assert r.returncode == 0, r
    assert s.req["image"] == {"id": "r2-3"} and s.req["region_name"] == "r2", s.req; s.run("finish", s.leases()[0]["name"], "--discard"); assert not s.up()
def other_provider():
    """A second provider with its own user and port, to test the provider interface."""
    s = Sim(); copy = s.d / "skill"; shutil.copytree(Path(TOOL).parent, copy); s.tool = str(copy / "gpu_lease.py")
    (copy / "providers/box.py").write_text("""import json, os
from pathlib import Path
from . import Provider
F = Path(os.environ["BOX"])
class PROVIDER(Provider):
    label = "Box"
    def types(self): return [{"name": "small", "about": "", "cents": 100, "arch": "x", "regions": ["here"]}]
    def instances(self): return json.loads(F.read_text()) if F.exists() else []
    def get(self, i): return next((x for x in self.instances() if x["id"] == i), None)
    def launch(self, name, type, region, key, image, filesystem, deadline):
        F.write_text(json.dumps([{"id": "b1", "name": name, "ip": "192.0.2.9", "port": 2222, "user": "root", "status": "active", "type": type, "region": region, "cents": 100}])); return "b1"
    def terminate(self, i): F.write_text("[]")
    def ssh_key(self, k): return "k"
""")
    s.env.update(BOX=str(s.d / "box.json"), FAKE_SSH_LOG=str(s.d / "ssh.log")); s.add("other", "mine")
    r = s.run("launch", "small", "--provider", "box", "--max-hours", "1", "--max-usd", "1", "--ssh-key", str(s.d / "id"), "--pull", f"res={s.d}/out"); assert r.returncode == 0 and "root@192.0.2.9 port 2222" in r.stdout, r
    o = s.run("status").stdout; assert "box small" in o and "NO LEASE: lambda_cloud other" in o, o
    assert s.run("finish", s.leases()[0]["name"]).returncode == 0 and (s.d / "box.json").read_text() == "[]" and (s.d / "out/a.txt").exists() and s.up()
    log = (s.d / "ssh.log").read_text().splitlines(); assert log and all("Port=2222" in x and ("root@192.0.2.9" in x or "-l root 192.0.2.9" in x) for x in log), log
def status_without_key():
    s = Sim(); r = s.run("status"); assert r.returncode == 0 and "no instances running" in r.stdout, r
    (s.d / "lambda_cloud.key").unlink(); r = s.run("status"); assert r.returncode == 3 and "CANNOT TELL" in r.stdout, r; assert s.run("status", "--quiet").stdout == ""
def limit_stops_writing_job():
    s = Sim(); s.launch(sec=12); s.run("job", s.name, "trap 'echo safe > res/checkpoint; exit 0' TERM; while :; do date +%N >> res/log; sleep 0.02; done"); assert s.closed() and not s.up()
    assert "results saved" in s.leases()[0]["reason"], s.leases(); assert (s.d / "out/checkpoint").read_text() == "safe\n" and (s.d / "out/log").read_bytes() == (s.remote / "res/log").read_bytes()
def limit_kills_stubborn_job():
    s = Sim(); s.launch(sec=15); s.run("job", s.name, "trap '' TERM; while :; do date +%N >> res/log; sleep 0.02; done"); assert s.closed() and not s.up()
    assert "results saved" in s.leases()[0]["reason"] and "was killed" in (s.d / "state/events.log").read_text(), s.leases()
def reserve_time():
    s = Sim(); assert s.launch(extra=["--reserve-minutes", "90"]).returncode == 1 and s.launches == 0
    s.launch(sec=8, extra=["--reserve-minutes", "0.3"]); (s.remote / "DOWN").touch(); time.sleep(9); assert s.up(); (s.remote / "DOWN").unlink(); assert s.closed() and not s.up() and "results saved" in s.leases()[0]["reason"], s.leases()
def reserve_ends():
    s = Sim(); s.launch(sec=6, extra=["--reserve-minutes", "0.05"]); (s.remote / "DOWN").touch(); assert s.closed() and not s.up() and "NOT CONFIRMED" in s.leases()[0]["reason"]
def large_results_early():
    s = Sim(); s.env["GPU_LEASE_MB_PER_S"] = "0.000001"; s.launch(sec=14); s.run("job", s.name, "sleep 60"); assert s.until(lambda: (s.d / "out/a.txt").exists()); e = (s.d / "state/events.log").read_text()
    assert "first version while the job runs" in e and "nearly up" not in e, e; assert s.closed() and not s.up() and "results saved" in s.leases()[0]["reason"]
def types_filters():
    s = Sim(); old = dict(IT); IT.update(gpu_description="X (24 GB PCIe)", specs={"gpus": 1, "vcpus": 30, "memory_gib": 200, "storage_gib": 1000})
    try:
        o = s.run("types", "--min-gpu-gb", "24", "--gpus", "1", "--max-usd", "10").stdout; assert "1x24GB" in o and "2.5h for $10" in o, o
        for no in (["--min-gpu-gb", "25"], ["--gpus", "2"], ["--arch", "arm64"]): assert "nothing fits" in s.run("types", *no).stdout, no
    finally: IT.clear(); IT.update(old)
    assert "gpu_1x_x" in s.run("types", "--min-gpu-gb", "80").stdout            # unknown size: shown
def key_exposed():
    s = Sim(); os.chmod(s.d / "lambda_cloud.key", 0o644); r = s.launch(); assert r.returncode == 1 and "chmod" in r.stderr and "SECRETKEY" not in r.stdout + r.stderr
tests = [v for k, v in list(globals().items()) if callable(v) and getattr(v, "__module__", "") == "__main__" and k != "Sim"]
def go(t):
    try: t(); return f"ok   {t.__name__}"
    except Exception: return f"FAIL {t.__name__}\n" + traceback.format_exc()[-900:]
t0 = time.time()
with ThreadPoolExecutor(8) as ex: res = list(ex.map(go, tests)); print(*res, sep="\n")
print(f"{time.time() - t0:.0f} s")
sys.exit(any(x.startswith("FAIL") for x in res))
