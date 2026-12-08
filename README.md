# verifier-kit

verifier-kit is a grading kit for agent tasks that run on [Harbor](https://github.com/harbor-framework/harbor).

Harbor runs a trial: it starts the containers, runs the agent, copies the declared files to the verifier and reads the
reward. A task knows its own inputs, how to drive its program and what counts as correct. Between the two sits a layer
that is the same whatever program or language a task is about, and that every task would otherwise write for itself:
running the agent's code safely, taking in its work, deciding the outcome and writing it. verifier-kit is that
layer.

```
Harbor         runs the trial: containers, the agent, copying declared files to the verifier, reading the reward
verifier-kit   the parts of grading that are the same for every task
Task           its inputs, how to drive its program, what counts as correct
```

## What it provides

| Part | What it does |
|---|---|
| `Worker`, `Session`, `Service` | Run the agent's code as a throwaway unprivileged user that cannot read the tests, write the reward or gain privileges, under limits, with every process it started killed and confirmed dead afterwards. `Worker` runs one command on copied-in files, `Session` runs several commands in one prepared folder, and `Service` runs a long-lived program with a readiness wait and time-limited requests. |
| `intake` and the collect step | Capture the agent's work when it finishes and hand it to the grader: a change to a repository, a delivered folder or file, or a snapshot from a side service. The collect step is generated from a few settings in `task.toml`. Only the graded paths count; anything else is put back or left behind, and ignored. |
| `outcome` | The only code that writes the reward. A run ends as a score, as a 0 with its reason for anything the agent caused, or with no reward when the grader itself failed, which Harbor records as an error and never as a score. |
| `measure` | Wall time, CPU time and peak memory of a command, taken by the grader from outside it. |
| `judge` | Model-based judging through rewardkit's judges, with a default prompt and three verdicts. |
| `run_as` | Runs a program of the grader's own, such as a database server that refuses to run as root, as a system account of the image, with the private paths closed and nothing inherited from the grader's environment. |
| `verify` command | Adds the kit to a task, regenerates the generated parts, merges template updates and checks tasks against the kit's rules. |

## A task that uses it

The task declares what is graded:

```toml
[metadata.verifier-kit]
intake   = "patch"
root     = "/app"
baseline = "6dbf2a41e4c4018232bc07b641d63eb6a0c3e172"
graded   = ["src/**"]
```

and its grader holds only what the task alone knows:

```python
from verifier_kit import Session, grade, intake, outcome


def main() -> None:
    tree = intake.apply()  # the clean copy plus the agent's change
    with Session(tree) as run:
        if run("make build", timeout=600).failed:
            outcome.fail("the build failed")
        report = run("./bin/driver", stdin="/tests/cases.json", timeout=900)  # the grader opens the file
    outcome.decide(passed=report.ok and matches_expected(report.stdout))


grade(main)
```

[`examples/sums`](examples/sums) is a complete task. The [quick start](docs/quickstart.md) builds one step by step,
[concepts](docs/concepts.md) explains the model and its limits, and the [reference](docs/reference.md) lists every
setting, function and command.

## Guarantees

For code run through `Worker`, `Session` or `Service`, in a separate verifier container where the grader runs as root:

- it cannot read or write the private paths, by default `/tests` and `/logs/verifier`;
- it runs as a fresh user with no privileges and cannot gain any, including through setuid programs;
- it inherits nothing from the grader's environment;
- it runs under a time limit, a process limit and a file-size limit;
- no process it started outlives the session, nor the command or service that started it once no other service
  of that session is running;
- nothing it left in the shared temporary folders, and none of its System V IPC objects, outlives the session, so a
  later session finds nothing of an earlier one;
- with `isolation = "namespaces"`, it shares no temporary folder, IPC object, process list or loopback network
  with a session open at the same time;
- if any of this cannot be established or cleaned up, the run ends without a reward.

`tests/boundary/test_cheats.py` holds a set of cheating submissions. Each one earns nothing behind the boundary, and
each one succeeds in a control run without it.

The kit does not make a grader's own checks correct. In particular, a verdict that the agent's code announces from
inside its own process, such as the result of a test suite compiled together with that code, can be forged by that
code. Decide verdicts outside: have the agent's code report what it observed, and compare that with expected values it
never holds. [Concepts](docs/concepts.md#judging-outside) says more.

## Requirements

- Harbor 0.25 or later, with the task's verifier in `environment_mode = "separate"` and running as root.
- Python 3.12 or later in the verifier image. The kit has no other dependency there.
- Git in both images for tasks whose work arrives as a change to a repository.
- Nothing of the kit is installed in the agent's image; the collect step needs only a POSIX shell and `tar` there.
- The `harbor lint` rules need a Harbor that supports a dataset's own lint rules; `verify check` runs anywhere.

## Installing into a task

Each task carries the kit as one wheel in `tests/verifier-kit/`, so a delivered task is self-contained and builds
offline.

```bash
tools/build.sh                                               # writes dist/verifier_kit-<version>-py3-none-any.whl
uv tool install dist/verifier_kit-2.2.0-py3-none-any.whl     # provides the verify command
verify init path/to/task --wheel dist/verifier_kit-2.2.0-py3-none-any.whl
verify check path/to/task
```

`init` places the wheel and its manifest, writes `tests/test.sh` and a starter `tests/grader.py` where the task has
none, adds the install lines to `tests/Dockerfile` and generates the collect step from the task's settings. After
changing `[metadata.verifier-kit]`, run `verify sync`. To move a task to a newer kit, run `verify update`; it also
moves a task from the kit's earlier name, Vision. `install.sh` puts the wheel and the same command into a dataset
repository, as `internal/verifier-kit/verify`.

## Documentation

The documents are in [`docs/`](docs) and published at <https://5eanxlee.github.io/verifier-kit/>: a
[quick start](docs/quickstart.md), the [concepts](docs/concepts.md) and the [reference](docs/reference.md).

For coding assistants the site also serves [`llms.txt`](https://5eanxlee.github.io/verifier-kit/llms.txt) and an MCP
server with two tools: one searches the documentation, the other reads a page or a section of it. The server is a
single Python file without dependencies, and it reads the published pages, so its answers follow the documentation.
With [uv](https://docs.astral.sh/uv/) installed, add it to Claude Code with:

```bash
claude mcp add verifier-kit-docs -- uv run https://5eanxlee.github.io/verifier-kit/mcp.py
```

A client that is set up through a JSON file, such as Claude Desktop or Antigravity (`mcp_config.json`), takes:

```json
{
  "mcpServers": {
    "verifier-kit-docs": {
      "command": "uv",
      "args": ["run", "https://5eanxlee.github.io/verifier-kit/mcp.py"]
    }
  }
}
```

If the client cannot find `uv`, give its full path. From a checkout, `python3 mcp/server.py` runs the same server.

## Development

```bash
tools/test.sh            # the whole suite, as root in a disposable container
python3 -m pytest tests/unit   # the tests that need no container
```

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Third-party components

`Worker` is the worker of Harbor's rewardkit package, included unmodified under the Apache License 2.0. Its files,
their source commit and the licence are in [`src/verifier_kit/_vendor/rewardkit`](src/verifier_kit/_vendor/rewardkit).
