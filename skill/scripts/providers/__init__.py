"""One file per GPU provider. See README.md, "Adding a provider"."""
import getpass, importlib, json, os, time
import urllib.error, urllib.request
from pathlib import Path

CONFIG = Path(os.environ.get("GPU_LEASE_CONFIG", str(Path.home() / ".config/gpu-lease")))
NAP = float(os.environ.get("GPU_LEASE_NAP", "10"))          # pause between status requests
HTTP_TIMEOUT = float(os.environ.get("GPU_LEASE_HTTP_TIMEOUT", "40"))


class ApiError(Exception):
    def __init__(self, http, code, msg):
        super().__init__(f"{code}: {msg}"); self.http, self.code = http, code

    @property
    def unsure(self):                         # the request may have been carried out
        return self.http == 0 or self.http >= 500


class NoCapacity(ApiError): pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):     # never send a key to another host
    def redirect_request(self, *a): return None


_open = urllib.request.build_opener(_NoRedirect).open


class Provider:
    """What a provider file must offer. All methods raise ApiError; prices are US cents per hour.

    An instance is a dict: id, name, ip, port, user, status ("active" when usable, "terminating", or anything else),
    type, region, cents. ip may be None while it boots.
    """
    name = label = console = ""
    _key = None

    def types(self): raise NotImplementedError                 # [{name, about, cents, arch, regions: [with free capacity]}];
    # also gpus, gpu_gb (per GPU), vcpus, ram_gb, disk_gb, or None where unknown
    def instances(self): raise NotImplementedError             # every instance that is not terminated
    def get(self, iid): raise NotImplementedError              # the instance, or None ONLY when it is certainly gone
    def launch(self, name, type, region, key, image, filesystem, deadline): raise NotImplementedError   # id. NoCapacity if full
    def terminate(self, iid): raise NotImplementedError        # must end the billing, not only stop the machine
    def ssh_key(self, public_key): raise NotImplementedError   # make sure the account has this key; returns what launch needs
    def images(self): return []                                # [{id, family, name, version, arch, region, updated}]
    def filesystems(self): return []                           # [{name, region, gb, mount, in_use}]

    @property
    def key_file(self): return CONFIG / f"{self.name}.key"

    def key(self):
        try:
            if self.key_file.stat().st_mode & 0o077: raise ApiError(401, "local/key", f"{self.key_file} is readable by others; run chmod 600 on it")
            self._key = self.key_file.read_text().strip() or self._key
        except OSError: pass                  # a watchdog goes on with the key it has already read
        if not self._key: raise ApiError(401, "local/no-key", f"no API key in {self.key_file}; the user must run 'setup' in their own terminal")
        return self._key

    def http(self, method, url, body=None, headers=None, error=lambda j: (None, None)):
        """JSON request. error: turns the provider's error JSON into (code, message)."""
        for attempt in range(5):
            req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json", "User-Agent": "gpu-lease/0.1", **(headers or {})})
            try:
                with _open(req, timeout=HTTP_TIMEOUT) as r: return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 4:
                    ra = e.headers.get("Retry-After", ""); time.sleep(min(60, float(ra) if ra.isdigit() else NAP)); continue
                try: code, msg = error(json.load(e))
                except Exception: code = msg = None
                raise ApiError(e.code, code or f"http/{e.code}", msg or str(e.reason))
            except (OSError, ValueError) as e: raise ApiError(0, "local/no-answer", str(e))
            except Exception as e: raise ApiError(0, "local/bad-answer", type(e).__name__)


def names():
    return sorted(p.stem for p in Path(__file__).parent.glob("*.py") if not p.stem.startswith("_"))


_loaded = {}


def load(name):
    if name not in names(): raise ApiError(400, "local/provider", f"unknown provider {name!r}; available: {', '.join(names())}")
    if name not in _loaded:
        p = importlib.import_module(f"{__name__}.{name}").PROVIDER(); p.name = name; _loaded[name] = p
    return _loaded[name]
