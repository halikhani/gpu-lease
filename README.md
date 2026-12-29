# gpu-lease

A Claude Code skill, and a plain command-line tool, for renting cloud GPUs without forgetting to give them back.

Every instance gets a **lease**: a time limit, a cost limit and the folders to save. A small background process on your machine (the watchdog) starts before the launch request. When the job ends or the time is up, it copies the results, compares checksums, terminates the instance and checks that it is really gone. No agent session has to stay open.

> **Status:** early. Tested on real Lambda instances: recipes from launch to termination, checked copies, and the time limit with a clean stop and a saved checkpoint. Tested only against a fake API: launching without asking, `rerun`, the early copy of large results and the reserve time.

| Provider | State |
|---|---|
| Lambda Cloud | tested on real instances (1x A10, 1x RTX 6000) |

## Install
Needs Python 3.11+, `ssh` and `rsync`, on a machine that stays on. Developed on Linux; macOS is untested.

```bash
git clone https://github.com/halikhani/gpu-lease.git
mkdir -p ~/.claude/skills && ln -s "$PWD/gpu-lease/skill" ~/.claude/skills/gpu-lease
python3 ~/.claude/skills/gpu-lease/scripts/gpu_lease.py setup     # asks for the API key, hidden
```

Then ask Claude for what you need, for example "run this benchmark on a rented H100, at most $10". If you do not name a GPU, it estimates the memory and time the job needs and suggests the cheapest free type that fits, with its reasons. It asks you before every launch, unless your preferences say otherwise.

### Recipes
For work you repeat, keep a `gpu-lease.toml` in the project. Claude can write it for you.
```toml
name = "train"                         # short label; also the folder name on the instance
copy = [".", {from = "~/data/small", to = "data"}]      # default: the whole project
exclude = ["checkpoints", "*.mp4"]
setup = "python3 -m venv .venv && .venv/bin/pip install -q -r requirements.txt"
env = "source .venv/bin/activate"      # goes before check and run
check = "python train.py --steps 5"    # a minute at most: proves it works there
run = "python train.py --out results"
results = ["results"]                  # folders the run writes; these come home
hours = 3                              # expected, with setup

[needs]
min_gpu_gb = 24                        # also: gpus, arch, min_disk_gb, types, image, filesystem

[variants.big]                         # optional: changes for `--variant big`
run = "python train.py --config big.yaml --out results"
needs = {min_gpu_gb = 80}
```
```bash
$GL recipe .                                             # checks it, shows copy size and prices, starts nothing
$GL up . gpu_1x_a10 --max-hours 4 --max-usd 6            # launch, copy, setup, check, run, save, terminate
$GL rerun . NAME --from check                            # after a failure: copy the fixed code and go on there
```
Results land in `cloud-results/NAME/`, a new folder for each rental. `.git`, virtual environments, `.env` and key files are never copied. If a link points outside the project, `recipe` and `up` say so before anything is launched; name such data under `copy`. A small example is in `examples/hello-gpu`.

A recipe runs commands on your instance and copies files to it: read one you did not write before using it.

### Your preferences
Tell Claude once, in the chat, how you want cloud runs handled:

> For cloud runs: go ahead without asking up to $15 per run and $40 this week, H100 or A10 only, terminate when done.

It shows you exactly what it will save, and saves it after your yes. From then on it can go from local tests to a bigger cloud run by itself: launch, run, save, terminate, report. The tool adds up closed rentals at their estimated cost and open ones at their maximum, and refuses anything beyond your limits; then Claude has to ask. Without preferences, it asks before every launch. Say "show my cloud preferences" or "ask me every time again" whenever you like.

This guards against mistakes, not against a hostile agent: a program running as you can read your API key and change these files.

## Without an agent
```bash
GL=~/.claude/skills/gpu-lease/scripts/gpu_lease.py
$GL types --min-gpu-gb 40 --gpus 1 --max-usd 10     # what is free now, and the hours that buys
$GL launch TYPE --max-hours 2 --max-usd 8 --name test --pull project/results=results/run1
# copy your code with rsync, then:
$GL job NAME 'bash run.sh' --dir project --then-finish
$GL status
```
`launch` prints the full NAME. Also: `finish`, `extend`, `pull`, `wait`, `adopt` (for an instance you started by hand), `images`, `filesystems`.

## What happens near the time limit
1. **Large results are copied early.** If the final copy would take long, a first version is copied while the job still runs.
2. **The job is asked to stop** 10 minutes before the limit (later on leases under 50 minutes, earlier for large results). It gets SIGTERM and 60 seconds to write a checkpoint, then it is killed.
3. **The final copy is made and its checksums compared**, with retries until the limit.
4. **The instance is terminated.** With `--reserve-minutes N`, it is kept up to N minutes longer, only if results are not saved yet. The reserve counts toward `--max-usd`.

To use step 2, let your job save on SIGTERM, for example `trap 'save_checkpoint; exit 0' TERM` in bash. This applies to work started with `job`.

## Limits you should know
- **Termination is not guaranteed.** If the watchdog's machine is off, asleep or offline, nothing enforces the limit until it is back. After a reboot, run `status`: it restarts the watchdogs.
- If saving keeps failing until the limit and any reserve time are used up, the instance is terminated **and those results are lost**.
- Costs shown are estimates, without tax or storage. Termination took 1 to 8 minutes in our tests, so a run that reaches its limit can cost a little more than the cap.
- The cost limit is per instance. A total over several rentals exists only for launches without asking.

## Settings
`~/.config/gpu-lease/config.json` (optional): `{"state_dir": "/local/disk/gpu-lease", "provider": "lambda_cloud"}`. Use a local disk if your home folder is on a network drive. API keys are in the same folder, one `PROVIDER.key` file each, readable only by you.

## Adding a provider
Add `skill/scripts/providers/NAME.py` with a class `PROVIDER(Provider)`. The methods are described in `providers/__init__.py`; `lambda_cloud.py` is an example. Three points matter most:
- `get` returns `None` only when the instance is certainly gone, never because of an error.
- `terminate` must end the billing, not just stop the machine.
- `launch` raises `NoCapacity` only when nothing was started.

A provider is listed as supported only after a real launch, job and terminate.

## Tests
`python3 tests/test_gpu_lease.py` (about 30 s, no account needed): a fake API and a fake ssh, with failures such as lost launch answers, refused terminations, broken copies, damaged files and a killed watchdog.

## License
MIT
