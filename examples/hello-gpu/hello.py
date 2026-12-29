"""Copies a 1 GB block inside GPU memory and reports the speed. Needs PyTorch (part of Lambda Stack)."""
import argparse, json, time
import torch

p = argparse.ArgumentParser(); p.add_argument("--seconds", type=float, default=5); p.add_argument("--out"); a = p.parse_args()
x = torch.ones(2**28, device="cuda"); y = torch.empty_like(x)
n, t = 0, time.time()
while time.time() - t < a.seconds:
    y.copy_(x); torch.cuda.synchronize(); n += 1
r = {"gpu": torch.cuda.get_device_name(0), "copies": n, "gb_per_s": round(n * x.numel() * 4 / 1e9 / (time.time() - t), 1)}
print(r)
if a.out: json.dump(r, open(a.out, "w"))
