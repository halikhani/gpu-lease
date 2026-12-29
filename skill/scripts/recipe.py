"""Recipes: a gpu-lease.toml in a project says what to copy, how to set up, check and run, and what to keep."""
import fnmatch, os, re, shlex, tomllib
from pathlib import Path

STAGES = ("setup", "check", "run")
FAILED = {"setup": 81, "check": 82}           # exit codes, so a failure before the real run is easy to tell
KEYS = {"name": str, "dir": str, "copy": list, "exclude": list, "env": str, "setup": str, "check": str, "run": str, "results": list, "hours": (int, float), "needs": dict}
NEEDS = {"min_gpu_gb": (int, float), "min_disk_gb": (int, float), "gpus": int, "arch": str, "types": list, "image": str, "filesystem": str}
OUT = "cloud-results"                         # local folder for results, one subfolder per rental
SKIP = [".git", "__pycache__", "*.pyc", ".venv", "venv", "node_modules", OUT, ".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*"]


class RecipeError(Exception): pass


def _typed(d, keys, where):
    for k, v in d.items():
        if k not in keys: raise RecipeError(f"unknown entry {k!r}{where}; known: {', '.join(keys)}")
        if not isinstance(v, keys[k]) or isinstance(v, bool): raise RecipeError(f"{k!r}{where} has the wrong type")


def _inside(p, what):
    if not isinstance(p, str) or not p or p.startswith(("/", "~", "-")) or ".." in Path(p).parts: raise RecipeError(f"{what} {p!r} must be a path inside the project folder, without '..'")
    return str(Path(p))


def load(path, variant=None):
    path = Path(path).expanduser().resolve()
    if path.is_dir(): path /= "gpu-lease.toml"
    try: r = tomllib.loads(path.read_text())
    except OSError: raise RecipeError(f"cannot read {path}")
    except ValueError as e: raise RecipeError(f"{path.name}: {e}")
    variants = r.pop("variants", {}); _typed(r, KEYS, "")
    if variant:
        if variant not in variants: raise RecipeError(f"no variant {variant!r}; there are: {', '.join(variants) or 'none'}")
        v = variants[variant]; _typed(v, KEYS, f" in variant {variant}"); needs = {**r.get("needs", {}), **v.get("needs", {})}; r.update(v); r["needs"] = needs
    r.setdefault("needs", {}); _typed(r["needs"], NEEDS, " in [needs]")
    for k in ("run", "results"):
        if not r.get(k): raise RecipeError(f"{k!r} is missing")
    root = path.parent; r["root"], r["variant"], r["variants"] = root, variant, list(variants)
    r["name"] = r.get("name") or re.sub(r"[^a-z0-9]+", "-", root.name.lower()).strip("-")[:30] or "job"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", r["name"]): raise RecipeError("'name' may have a-z, 0-9 and - only")
    r["dir"] = _inside(r.get("dir", r["name"]), "'dir'"); r["results"] = [_inside(x, "result folder") for x in r["results"]]
    if r["dir"] == "." or "." in r["results"]: raise RecipeError("'dir' and 'results' must name folders, not '.'")
    home = Path.home(); private = [home / ".ssh", home / ".config", home / ".aws", home / ".claude"]; r["sources"] = []
    for c in r.get("copy", ["."]):
        if isinstance(c, str): src, to = root / _inside(c, "'copy' entry"), _inside(c, "'copy' entry")
        elif isinstance(c, dict) and set(c) == {"from", "to"}: src, to = root / Path(c["from"]).expanduser(), _inside(c["to"], "'to'")
        else: raise RecipeError(f"'copy' entry {c!r}: write \"folder\" or {{from = \"...\", to = \"...\"}}")
        src = src.resolve()
        if not src.exists(): raise RecipeError(f"to copy, but not there: {src}")
        if src in (home, *home.parents) or any(src == p or p in src.parents for p in private): raise RecipeError(f"refusing to copy {src}: it can hold keys")
        r["sources"].append((src, to))
    return r


def _covered(r, src, to):
    """Places under this source that another copy entry fills: that entry wins."""
    rel = [os.path.relpath(t, to) for s, t in r["sources"] if (s, t) != (src, to)]
    return [x for x in rel if x != "." and not x.startswith("..")]


def excludes(r, src, to):
    return [f"--exclude={x}" for x in SKIP + r.get("exclude", [])] + [f"--exclude=/{x}" for x in r["results"] + _covered(r, src, to)]


def broken_links(r):
    """Links that will point nowhere on the instance, as (link, target)."""
    out = []
    for src, to in r["sources"]:
        if not src.is_dir(): continue
        skip = SKIP + r.get("exclude", []); fixed = r["results"] + _covered(r, src, to)
        for d, dirs, files in os.walk(src):
            rel = lambda n: os.path.relpath(os.path.join(d, n), src)
            keep = lambda n: rel(n) not in fixed and not any(fnmatch.fnmatch(n, x.strip("/")) or fnmatch.fnmatch(rel(n), x.strip("/")) for x in skip)
            dirs[:] = [n for n in dirs if keep(n)]
            for n in dirs + [f for f in files if keep(f)]:
                p = os.path.join(d, n)
                if os.path.islink(p):
                    t = os.readlink(p); full = os.path.normpath(os.path.join(d, t))
                    if os.path.isabs(t) or not (full + "/").startswith(f"{src}/"): out.append((rel(n), t))
    return out


def script(r, first="setup"):
    """One script for the instance. Stages start in the project folder; 'env' comes before check and run."""
    out = []
    for s in STAGES[STAGES.index(first):]:
        body = r.get(s)
        if not body: continue
        if s != "setup" and r.get("env"): body = r["env"] + "\n" + body
        out.append(f"echo \"== {s} $(date +%T)\"\nbash -eo pipefail -c {shlex.quote(body)}\ncode=$?")
        out.append(f"[ $code = 0 ] || {{ echo \"== {s} FAILED, exit code $code\"; exit {FAILED.get(s, '$code')}; }}")
    return "\n".join([f"mkdir -p {shlex.join(r['results'])}", *out, "echo \"== done $(date +%T)\""])
