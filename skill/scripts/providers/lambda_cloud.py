"""Lambda On-Demand Cloud. API: https://docs.lambda.ai/api/cloud"""
import os, re, secrets, urllib.parse
from . import ApiError, NoCapacity, Provider

API = os.environ.get("GPU_LEASE_LAMBDA_API", "https://cloud.lambda.com") + "/api/v1"


class PROVIDER(Provider):
    label, console = "Lambda Cloud", "https://cloud.lambda.ai/instances"

    def call(self, method, path, body=None):
        return self.http(method, API + path, body, {"Authorization": "Bearer " + self.key()}, lambda j: (j["error"]["code"], j["error"]["message"]))

    @staticmethod
    def plain(i):
        t = i["instance_type"]
        return {"id": i["id"], "name": i.get("name") or "", "ip": i.get("ip"), "port": 22, "user": "ubuntu", "status": i["status"],
                "type": t["name"], "region": i["region"]["name"], "cents": t["price_cents_per_hour"]}

    def types(self):
        out = []
        for n, t in self.call("GET", "/instance-types")["data"].items():
            it = t["instance_type"]; sp = it.get("specs", {}); gb = re.search(r"(\d+) ?GB", it["gpu_description"])      # the API gives GPU memory only as text
            out.append({"name": n, "about": it["description"], "cents": it["price_cents_per_hour"], "arch": it["architecture"], "gpus": sp.get("gpus"),
                        "gpu_gb": int(gb[1]) if gb else None, "vcpus": sp.get("vcpus"), "ram_gb": sp.get("memory_gib"), "disk_gb": sp.get("storage_gib"),
                        "regions": [r["name"] for r in t["regions_with_capacity_available"]]})
        return out

    def instances(self):
        out, tok = [], None
        while True:
            r = self.call("GET", "/instances?page_size=100" + ("&page_token=" + urllib.parse.quote(tok, safe="") if tok else ""))
            out += r["data"]; tok = r.get("page_token")
            if not tok: return [self.plain(i) for i in out if i["status"] != "terminated"]

    def get(self, iid):
        try:
            i = self.call("GET", f"/instances/{iid}")["data"]
            return None if i["status"] == "terminated" else self.plain(i)
        except ApiError as e:
            if e.http != 404: raise
        return next((i for i in self.instances() if i["id"] == iid), None)

    def launch(self, name, type, region, key, image, filesystem, deadline):
        body = {"name": name, "instance_type_name": type, "region_name": region, "ssh_key_names": [key],
                "tags": [{"key": "managed-by", "value": "gpu-lease"}, {"key": "first-deadline", "value": deadline}]}
        if image: body["image"] = {"id": image}
        if filesystem: body["file_system_names"] = [filesystem]
        try: return self.call("POST", "/instance-operations/launch", body)["data"]["instance_ids"][0]
        except ApiError as e:
            if e.code.endswith("insufficient-capacity"): raise NoCapacity(e.http, e.code, "not enough capacity")
            raise

    def terminate(self, iid): self.call("POST", "/instance-operations/terminate", {"instance_ids": [iid]})

    def ssh_key(self, public_key):
        for k in self.call("GET", "/ssh-keys")["data"]:
            if k["public_key"].split()[:2] == public_key.split()[:2]: return k["name"]
        n = "gpu-lease-" + secrets.token_hex(3)
        self.call("POST", "/ssh-keys", {"name": n, "public_key": public_key}); print(f"added this machine's public SSH key to the account as {n}")
        return n

    def images(self):
        return [{"id": i["id"], "family": i["family"], "name": i["name"], "version": i["version"], "arch": i["architecture"], "region": i["region"]["name"],
                 "updated": i["updated_time"]} for i in self.call("GET", "/images")["data"]]

    def filesystems(self):
        return [{"name": f["name"], "region": f["region"]["name"], "gb": f.get("bytes_used", 0) / 1e9, "mount": f["mount_point"], "in_use": f["is_in_use"]}
                for f in self.call("GET", "/file-systems")["data"]]
