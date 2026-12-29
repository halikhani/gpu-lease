---
name: gpu-lease
description: Launch, use and terminate rented cloud GPU instances (H100, A100, ...; provider: Lambda Cloud) with a time and cost limit and a watchdog that terminates them. Use when work needs a rented GPU, when the user mentions Lambda, a GPU rental, a cloud GPU node or instance, or asks what is running or what it costs, and to put a limit on an instance started by hand.
---
# Rented GPU instances

`GL=~/.claude/skills/gpu-lease/scripts/gpu_lease.py` (each command has `--help`). Shell variables do not last between Bash calls: set `GL` in each call. Never call the provider's API another way. More than one provider: `--provider` on `setup`, `types`, `images`, `filesystems`, `launch` and `adopt`.

Each instance has a lease (time limit, cost limit, result folders) and a detached watchdog on this machine. The watchdog saves the result folders and terminates the instance at the limit, or when the job ends with `--then-finish`, even with no Claude session open.

## Rules
- **Ask before each launch**, giving type, region, $/h, hours and the most it can cost, taken from `types` now. One OK covers that launch and terminating that instance. `extend`, a relaunch, or a second instance needs a new OK. An OK for a plan is not an OK to rent.
- Terminate or adopt only instances this tool leased. For `NO LEASE` in `status`, ask the user; it may be theirs or a teammate's.
- Never read, print or ask for the API key. If it is missing, ask the user to run `python3 <full path of GL> setup` in their own terminal (not with `!`).
- `--discard` loses everything on the instance. Use it only if nothing there is worth keeping.
- "UNSURE" or "NOT CONFIRMED" (exit code 3): do not launch again. Run `status` and tell the user.
- Before you end a turn with an instance up, say so, with its limit and cost. When done: `finish`, then `status`, then report the final cost.

## Steps
1. Prepare everything first (code, rehearsal, sizes to copy): the clock costs money.
2. `$GL status`, then choose the type (next section). No capacity: `--wait-capacity MIN`.
3. After the OK, in the background (booting takes minutes):
   `$GL launch TYPE --max-hours 3 --max-usd 12 --name e9 --pull project/results/e9=results/e9`
   It prints `READY <name> H=ubuntu@<ip>`. Options: `--region`, `--image` (see `images`; default: the provider's own), `--filesystem` (tied to its region).
4. Copy and set up with ordinary ssh/rsync to `$H`.
5. `$GL job NAME 'bash run.sh' --dir project --then-finish`: runs detached, log in `~/gpu_lease_job.log` there. Leave out `--then-finish` if you must look at the results before the instance goes.
6. `$GL wait NAME` in the background tells you when the job ends. Do not poll.
7. `$GL finish NAME`: copies, compares checksums, terminates, waits until that is confirmed. If the copy fails, or a result folder is missing or empty, it does not terminate.

## Choosing the type
If the user named one, use it; say so if it clearly does not fit. Otherwise estimate, then compare what is free now.
1. **Memory of one GPU.** Best is a measured peak (an earlier run, or `nvidia-smi` on a local GPU). Otherwise estimate and add 20-30%:
   - inference: parameters x bytes each (fp16 2, int8 1, int4 0.5), plus KV cache and activations, which grow with batch and context;
   - full training with Adam: roughly 16 bytes per parameter, plus activations; LoRA: the weights plus a little, plus activations.
   - Several models at once: add them up.
2. **Hard needs.** x86_64 or arm64 (GH200 is arm64: many wheels and images do not work), a GPU feature such as MIG (A100 and H100 have it, A10 does not), disk for data and checkpoints, CPU count, the exact GPU if results must be comparable. Several GPUs only if the code uses them.
3. **Time.** From an earlier run, scaled with care. Add setup and copying. With no basis, say so and propose a short pilot on the cheapest type that fits.
4. `$GL types --min-gpu-gb 40 --gpus 1 --max-usd 10` lists what is free now, and the hours the budget buys.
5. **Pick the lowest total cost (price x hours), not the lowest price per hour**, among those that fit with margin. Do not pay for a bigger GPU without a reason.
6. In the request for the OK, give the pick, the estimate and what it is based on (measured or guessed), and the next best option with its cost.

## Know this
- 10 minutes before the limit (later on short leases, earlier for large results) the watchdog sends the `job` SIGTERM, kills it after 60 s, makes the final checked copy and terminates. Plan the work to end before that, and let long jobs write a checkpoint on SIGTERM. Work started by plain ssh is not stopped, so its files may still be changing.
- Large results are first copied while the job runs, which can disturb measurements.
- `--reserve-minutes N` on `launch`: extra time used only if results are not saved by the limit. It counts toward `--max-usd`; include it in the cost you ask the user to approve. Suggest it when the results matter.
- When the limit and the reserve are over it terminates even if saving failed. A failed job keeps the instance 30 more minutes for a fix; start a new `job` in that time.
- `--pull` copies over files of the same name: use a fresh local folder. If that folder cannot be written, results go to `rescue/` in the state folder (`~/.local/state/gpu-lease`, or `state_dir` in `~/.config/gpu-lease/config.json`). Job logs: `NAME-job/` there. Events: `events.log` there.
- With `--then-finish`, the watchdog makes one short ssh call a minute.
- If this machine reboots, the watchdogs are gone until the next `status`, which restarts them.
- Started by hand: `$GL adopt INSTANCE_ID --max-hours H --max-usd U --pull ...`, once the user names it.
