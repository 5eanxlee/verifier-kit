# Reference

- [Settings](#settings)
- [Files in a task](#files-in-a-task)
- [The `verify` command](#the-verify-command)
- [`verifier_kit.grade` and `verifier_kit.outcome`](#verifier_kitgrade-and-verifier_kitoutcome)
- [`verifier_kit.intake`](#verifier_kitintake)
- [`verifier_kit.Session`](#verifier_kitsession)
- [`verifier_kit.Service` and `verifier_kit.ready`](#verifier_kitservice-and-verifier_kitready)
- [`verifier_kit.Worker`](#verifier_kitworker)
- [`verifier_kit.run_as`](#verifier_kitrun_as)
- [`verifier_kit.measure`](#verifier_kitmeasure)
- [`verifier_kit.files`](#verifier_kitfiles)
- [`verifier_kit.judge`](#verifier_kitjudge)
- [Errors](#errors)
- [What the verifier writes](#what-the-verifier-writes)
- [The capture folder](#the-capture-folder)
- [What the agent's image needs](#what-the-agents-image-needs)

## Settings

A task declares its settings in `task.toml` under `[metadata.verifier-kit]`. `verify sync` copies them to
`tests/verifier-kit.json`, which the grader reads.

| Key | Default | Meaning |
|---|---|---|
| `intake` | `"none"` | How the agent's work arrives: `"patch"` (a change to a Git repository), `"files"` (a folder it delivers), `"file"` (one file it delivers) or `"none"`. |
| `root` | | The repository folder for `patch`; the delivered folder for `files`; the delivered file for `file`. The same absolute path in the agent's container and in the verifier. |
| `baseline` | | For `patch`: the commit the agent started from, in lower-case hex. The verifier's copy of the repository must be checked out at it. |
| `graded` | | Path patterns, relative to `root`, that are graded. For `patch`, everything else the agent changed is put back; for `files`, everything else is left behind. Not used for `file`. |
| `ignored` | `[]` | Path patterns inside `graded` that are not graded, such as the paths of the grader's own hidden files. |
| `exclude` | `[]` | For `files`: names of files or folders, at any depth, that are never collected, such as `node_modules` or `.venv`. Shell wildcards are allowed; slashes are not. |
| `allow_symlinks` | `true` | Whether the agent's work may hold symbolic links on the graded paths. With `true`, a link that stays inside the tree is kept, and one that leaves it is left out and listed. With `false`, any link the work adds or changes on the graded paths ends the run as a 0. A link the repository already held is not the agent's and never counts. |
| `max_bytes` | 64 MiB for `patch`, 1 GiB for `files` and `file` | The largest capture accepted: the patch, or the archive of the delivered files. A larger one scores 0. |
| `max_files` | `20000` | For `files`: the most graded files accepted. |
| `stop` | `"user"`, or `"none"` when the agent is root | Which processes the collect step freezes before capturing: `"user"` freezes every process of the agent's user and confirms it; `"all"` freezes every process in the container but the first; `"none"` freezes nothing. |
| `agent_user` | `[agent].user` in `task.toml`, else `root` | The user the agent runs as. |
| `collect_timeout_sec` | `300` | The time limit of the collect step. |
| `scale` | `"binary"` | `"binary"` for a reward of 0 or 1; `"continuous"` for any number from 0 to 1. |
| `deadline_sec` | `[verifier].timeout_sec` less 60 seconds | Seconds within which the grader must write an outcome. Keep it below `[verifier].timeout_sec`, or Harbor stops the verifier first and the trial ends as an error whatever `on_deadline` says. |
| `on_deadline` | `"zero"` | How a run that reaches the deadline ends: `"zero"`, as a 0 with the reason recorded, or `"error"`, without a reward, as Harbor treats a verifier that runs out of time. |
| `private_paths` | `["/tests", "/logs/verifier"]` | Folders closed to the agent's code in the verifier. |
| `isolation` | `"users"` | How sessions are kept apart. `"users"`: each is a user of its own, and what it leaves is removed when it closes. `"namespaces"`: each also has its own temporary folders, shared memory, message queues, view of the running processes and loopback network, so that two sessions open at the same time share none of them. That needs a verifier with more privilege, which `sync` grants in `tests/docker-compose.yaml`. See [Sessions open at the same time](#sessions-open-at-the-same-time). |
| `[[metadata.verifier-kit.snapshot]]` | | A file a side service writes after the agent has finished: `service`, `command`, `path`, and optionally `user` and `timeout_sec` (120). |

Patterns follow the rules of Git's `:(glob)` pathspecs: `*` and `?` stay within one path segment, `**` spans any number
of folders, and a pattern without wildcards names a file or everything below a folder. `src/**` covers every file
under `src`; `**/*.py` covers every Python file. `root` and the patterns may hold letters, digits and
`. _ / - * ? [ ] { } ! @ + , = ~ ^`; no spaces or other characters. A file standing at the name of a folder that an
`ignored` pattern leads through, such as `tests/hidden` for `tests/hidden/**`, is not graded either.

For `files`, the collect step packs the folders and files that the patterns name before their first wildcard: `src`
for `src/**/*.ts`, the whole root for `**/*.py`. Start patterns with a folder name where you can, and use `exclude`
for dependency folders, so that leftovers neither travel nor count against the limits.

The grader can read the settings with `verifier_kit.config.load()`, which returns them as an object with one attribute per
key.

## Files in a task

| Path | Written by | Notes |
|---|---|---|
| `tests/verifier-kit/verifier_kit-<version>-py3-none-any.whl` | `init`, `update` | The kit. The task's `tests/Dockerfile` installs it. |
| `tests/verifier-kit/manifest.json` | `init`, `update` | The kit's version, the wheel's hash and the templates the task took. |
| `tests/verifier-kit.json` | `sync` | The settings, for the grader. Copy it to `/tests/` in `tests/Dockerfile`. |
| `tests/docker-compose.yaml` | `sync`, with `isolation = "namespaces"` | Gives the verifier's container `SYS_ADMIN`, `NET_ADMIN` and `apparmor:unconfined`. Written when the task has no such file; a compose file of the task's own is left alone and must grant the same. |
| The block at the end of `task.toml` between `# verifier-kit:begin` and `# verifier-kit:end` | `sync` | The collect hooks and artifact entries. |
| The lines in `tests/Dockerfile` between `# verifier-kit:begin install` and `# verifier-kit:end install` | `sync` | Install the kit and check the image can run it. Place them after Python is available. They use the `python3` found on `PATH` while the image builds, and `tests/test.sh` uses the one found when it runs; both must be the same interpreter. |
| `tests/test.sh` | `init`; merged by `update` | The entry point. It runs `python3 -E -s /tests/grader.py`, so the grader can import modules beside it in `/tests` and nothing from the environment or the working folder. A task may add lines to it. |
| `tests/grader.py` | `init` writes a starter | The task's own. |

A task that declares its own `[[verifier.collect]]` hook for the main service, or an artifact entry for the agent's
work, must remove it: the kit captures the work itself. Other entries of a top-level `artifacts = [...]` list are
rewritten as `[[artifacts]]` tables. `init` and `sync` say which applies, and `init` checks before it writes anything.

The kit's one artifact entry is `/logs/artifacts`, the folder Harbor collects in every trial, declared explicitly so
that it keeps arriving if Harbor stops collecting it by default. The capture folder lies inside it. A task that
already declares `/logs/artifacts` keeps its own entry.

If the task pins a prebuilt verifier image in `[verifier.environment]`, Harbor does not build `tests/Dockerfile`:
rebuild and repin the image after `init` or `update`, or the old grader keeps running.

## The `verify` command

Installing the kit with `pip` or `uv` provides `verify`. From a checkout of the kit, or in an image that only
unpacked the wheel, the same command is `python3 -m verifier_kit`. In a dataset it is the launcher that `install.sh`
puts there, `internal/verifier-kit/verify`.

| Command | Does |
|---|---|
| `verify init TASK...` | Adds the kit to tasks that declare `[metadata.verifier-kit]`. Pass `--wheel` unless running from the wheel. |
| `verify sync TASK...` | Rewrites the generated parts from the settings. Run it after changing them. |
| `verify update TASK...` | Moves tasks to this version: replaces the wheel, merges templates three ways and syncs. A template whose edits collide with the kit's is left alone, the kit's version is written beside it as `<name>.verifier-kit-new`, and the command exits 1. A task still under the kit's earlier name, Vision, is renamed first: its settings table, its generated parts, the kit's folder and the imports in its Python files. Whatever else in the task still says "vision" is listed. |
| `verify check TASK...` | Lists departures from the kit's rules and exits 1 if there are any. |
| `verify capture TASK SOURCE OUT` | Writes the [capture folder](#the-capture-folder) the collect step would have written, from a patch file or a delivered file or folder already at hand. For grading a recording made before the task used the kit, or a piece of work without running an agent. |
| `verify selfcheck` | In a verifier container: verifies the boundary. With `--image`: only checks that the image can run the kit. |
| `verify version` | Prints the version. |

A path may be a task folder or a folder of tasks.

The install lines call the `python3` that is first on `PATH` when the image builds. `tests/test.sh` must run the same
one.

The rules `check` applies, each also a `harbor lint` rule through `verifier_kit.lint`:

| Rule | Requires |
|---|---|
| `verifier-kit/installed` | Exactly one kit wheel, matching its manifest and the released wheel of that version. |
| `verifier-kit/in-sync` | The generated parts match the settings. |
| `verifier-kit/isolation` | With `isolation = "namespaces"`, `tests/docker-compose.yaml` gives the verifier's `main` service the privileges that namespaces need. Without the setting, no compose file generated for it is left behind. |
| `verifier-kit/reward-written-by-kit` | No script of the task under `tests/` writes `reward.txt` or `reward.json`. |
| `verifier-kit/no-privilege-code` | No script of the task under `tests/` drops privileges by hand (`setpriv`, `runuser`, `su`, `os.setuid`, ...). The submission runs through `Worker`, `Session` or `Service`, and a program of the grader's own that needs a system account through `run_as`. |
| `verifier-kit/separate-verifier` | `[verifier]` uses `environment_mode = "separate"` and runs as root. |
| `verifier-kit/entry-point` | `tests/test.sh` runs the file that passes a grader to `verifier_kit.grade()`, itself or through scripts it names. A task moved to the kit that kept its old `test.sh` fails this rule. |

The two rules about code read the scripts under `tests/`: files ending in `.py`, `.sh` or `.bash`, and files whose
first line names an interpreter. A `Dockerfile` is not read, since its steps run when the image is built and not when
the task is graded.

## `verifier_kit.grade` and `verifier_kit.outcome`

```python
from verifier_kit import grade, outcome
```

**`grade(main, *, deadline=None, on_deadline=None, scale=None, selfcheck=True)`** runs the grader function `main`, writes the outcome
and exits. Call it once, at the end of `tests/grader.py`. Nothing is written until `main` has returned and every
session it opened is closed and confirmed empty.

- `deadline`: seconds within which an outcome must be written; defaults to the `deadline_sec` setting.
- `on_deadline`: how a run that reaches the deadline ends; defaults to the `on_deadline` setting. With `"zero"` it
  scores 0, and the reason says whether the submission was running or the grader's own code was. With `"error"`
  it ends without a reward. Either way it makes no difference which code was running: a command cut short, a
  request that ran out of time, no time left for the next step, and the grader's own code are all the deadline.
- `scale`: `"binary"` or `"continuous"`; defaults to the `scale` setting.
- `selfcheck`: verify the boundary when the first session opens, before any of the submission's code runs. A failure
  is a fault. The kit's own unpacking of a change or a delivery runs in a session too, so only a grader that takes
  in nothing and runs nothing goes unchecked.

How `main` ends decides the outcome:

| `main` ends by | Outcome |
|---|---|
| `outcome.decide(passed=True)` or `outcome.decide(score=x)` | That score. |
| `outcome.decide()`, or returning after recording checks | 1 when every recorded check passed, else 0. |
| `outcome.fail(reason)`, or any unhandled `verifier_kit.Fail` | 0, with the reason recorded. |
| `outcome.fault(reason)`, an unhandled `verifier_kit.Fault`, or any other exception | No reward. |
| Returning with no check recorded, or exiting | No reward. |

| Function | Does |
|---|---|
| `outcome.check(name, passed, message="", *, duration=0.0)` | Records one check for the report; returns `passed`. |
| `outcome.expect(results, expected, *, messages=None, durations=None)` | Records one check per expected name from a mapping of name to bool; a name with no result fails as "did not run". Returns whether all passed. Results under other names are listed in the details. `messages` and `durations` map names to a test's output and its seconds. |
| `outcome.observations(name, output, expected, *, marker=None, max_bytes=16 MiB)` | Records one check: whether the lines a run wrote are exactly the lines the grader expected. `output` is text or bytes, usually `Result.stdout`; `expected` is a list of lines. With `marker`, only lines that start with it are observations, taken without it, and other output counts neither way. A missing, an extra or a changed line fails; nothing is trimmed but one final line break; an observation that is not UTF-8, and output over `max_bytes`, fail too. The message gives the first difference only. Returns whether it passed. See [Judging outside](concepts.md#judging-outside). |
| `outcome.decide(*, passed=None, score=None, reason="")` | Ends the run with a score. |
| `outcome.fail(reason, **details)` | Ends the run as a 0 the submission caused. |
| `outcome.fault(reason)` | Ends the run without a reward. |
| `outcome.blame(reason)` | A context manager: any exception inside becomes `Fail(reason)`. Put it around code that parses what the submission produced. |

`Fail` and `Fault` are ordinary exceptions, so that a task can catch them where it means to. A broad
`except Exception` in the task's code catches them too: catch narrowly, or re-raise them.

| Function | Does |
|---|---|
| `outcome.metric(name, value)` | Adds a named number to `reward.json`. |
| `outcome.note(**details)` | Adds entries to `reward-details.json`. |
| `outcome.remaining()` | Seconds the submission may still run before the deadline, or `None`. |

`decide` leaves the function by raising an exception that does not derive from `Exception`, so a broad
`except Exception` in the task's code cannot swallow it.

Check names become the test names in `ctrf.json`. Keep the names that anything downstream matches on. Every check is
also printed, one line each, so the verifier's log shows what ran.

A command's own `timeout` is separate from the deadline: a command stopped at its timeout returns with `timed_out`
set, and the grader decides what that means. The deadline is the limit on the whole run. A task whose honest
solutions may be slowed by the machine and not by their own work, and that would sooner lose such a run than score
it 0, sets `on_deadline = "error"`.

## `verifier_kit.intake`

```python
from verifier_kit import intake
```

| Function | Does |
|---|---|
| `intake.apply(*, tree=None)` | For `intake = "patch"`. Checks the collect step's record, applies the captured change to the verifier's clean checkout (`tree`, default `root`) as a throwaway user, puts back every path outside the graded ones, and every graded path the change turned into a link to somewhere outside the tree, and returns the folder, owned by root. The checkout must be at `baseline` with nothing changed. Files of the checkout that Git ignores, such as installed dependencies or a build folder, are the grader's own and stay as they are. |
| `intake.files()` | For `intake = "files"` and `"file"`. Unpacks the delivery at `root` and returns a `Delivered`. For `files`, `root` becomes a folder holding exactly the delivered entries on the graded paths: regular files, the folders around them, and links that stay inside it. For `file`, `root` is the one delivered file, or absent. Whatever the verifier's image held at `root` is removed first. Iterate the result for the names of the regular files; `read(name, max_bytes=...)` returns bytes or `None`; `path(name)` is the file's location; `sizes` maps names to sizes; `root` is the folder. |
| `intake.snapshot(path)` | The file a side service wrote, as a `Path`. |
| `intake.apply_patch(patch, *, tree=None)` | Applies one of the grader's own patches, such as hidden tests, to the tree. Git reads no setting from the tree while it does, so it is safe after a session owned the tree. |
| `intake.restore(source, *, tree=None)` | Copies the grader's own files over the tree, never through a link. |

Outcomes:

| Situation | Result |
|---|---|
| The collect step refused the capture: too large, the repository destroyed, the agent's processes not stopping | `Fail`: 0 with the reason. |
| The change does not apply to the baseline | `Fail`. |
| The changed or delivered files could not be read by the agent's own user | `Fail`. |
| The change reaches a Git-ignored file of the verifier's checkout outside the graded paths | `Fail`. |
| More files or bytes delivered than allowed, or an archive that cannot be read | `Fail`. |
| A link on the graded paths, when the task sets `allow_symlinks = false` | `Fail`. |
| No record from the collect step, or a record that does not match the capture | `Fault`. |
| The verifier's checkout is not clean, or not at the baseline | `Fault`. |

The details file lists the paths that were ignored: for a patch, those put back; for files, the entries not graded
and any link or special file that could not be unpacked safely. The collect step already limits a change to the
graded paths, so for a patch the list normally holds only links out of the tree, each marked as one.

A change is captured as Git sees it, so a new file that the repository's `.gitignore` files cover is not part of it,
as it would not be part of a commit. The details list such files on the graded paths as `gitignored_paths`, so that
a source file placed in an ignored folder such as `build/` is not lost without a trace. A task whose graded source
may lie in such a folder should say in its instruction that ignored files are not graded.

A link inside the tree is kept as the change made it, even when its target is missing or is a folder. A tool of
the grader's that follows links then fails on such a path, and an unhandled failure of the grader's own tool ends
the run without a reward. So read the tree without following links: `files.regular_files(tree)` lists the regular
files and skips every link, `session.read` and `files.read` return `None` for one, and `outcome.blame(reason)`
around a tool that reads the tree turns its failure into a 0.

A task may refuse links altogether with `allow_symlinks = false`. The stricter rule costs correct work its score
whenever that work holds a link, so use it where a link on the graded paths has no honest purpose, and state the
rule in the task's instruction: an agent cannot guess it.

## `verifier_kit.Session`

```python
from verifier_kit import Limits, Session
```

**`Session(tree=None, *, owner="session", env=None, limits=None, private_paths=None, network=None, share=())`** is a
throwaway unprivileged user and the folder it works in. Use it with `with`.

- `tree`: the prepared folder. With `owner="session"` the whole tree is given to the session's user. With
  `owner="root"` it becomes root's, readable by others and writable by none of them; the user can then write only
  under its home folder. Either way the whole tree is walked once. To run several sessions on one read-only folder,
  prepare it once and open the sessions without a tree, passing `cwd=` to each command.
- `env`: added to a minimal environment (`PATH`, `HOME`, `TMPDIR`, `LANG`, `USER`, `LOGNAME`). Nothing is inherited.
- `limits`: a `Limits`.
- `private_paths`: defaults to the `private_paths` setting.
- `network` and `share`: for a task with `isolation = "namespaces"`; see
  [Sessions open at the same time](#sessions-open-at-the-same-time).

The session's home is `session.home`, a folder of its own under `/run/verifier-kit/`, and it is also the session's
`TMPDIR`. Every folder above it can be listed by the session's user and changed only by root, so a program that
reads each folder of its own path works there, and the path always leads to the home. The path is as long in
one session as in any other, so the environment a command starts with has the same size in every session: a
count of instructions or another measurement that depends on where a program's stack begins can be compared
between two sessions.

A command starts as it would under a shell: with the default signal handling, so that a pipeline's writer ends
quietly when its reader has gone, and with standard streams it owns, so that it can reopen `/dev/stdin`,
`/dev/stdout` and `/dev/stderr` by path. A file of the grader's passed as `stdin` or `stdout` stays the grader's.
Each command costs a few interpreter starts on top of its own time, some tens of milliseconds; a suite of thousands
of short cases runs faster through one driver command that reports what each case produced.

A command's standard streams are files, so that a process it leaves behind cannot hold the grader up. A file can be
sought in, shows its size, can be cut short again after it was written, and counts against `file_bytes`. With
`pipes=True` the three streams are pipes instead, as a shell pipeline gives them: the command cannot seek in them,
learn how much input is to come or change what it has written, and `file_bytes` does not count what it writes to
them. Use it for a program that is meant to work on a stream, and for a command that may write no file at all:
with `Limits(file_bytes=0)` and `pipes=True` its output is still captured.

| Member | Does |
|---|---|
| `session.run(command, *, timeout, stdin=b"", env=None, cwd=None, stdout=None, pipes=False)` | Runs one command to completion and returns a `Result`. A string runs under `/bin/sh -c`; a sequence runs as given. `cwd` defaults to the tree; the command enters it as the session's user, and a directory it cannot enter fails the command with exit status 126. `stdin` is bytes, or the path of a file of the grader's. `stdout` names a file of the grader's to receive standard output. `pipes=True` makes the command's standard streams pipes. Calling the session itself does the same: `run(...)`. |
| `session.service(command, **options)` | Returns a `Service`. |
| `session.read(relative, *, max_bytes=...)` | A regular file below the tree as bytes, read without following links, or `None`. For a file under the home folder, use `files.read(session.home, relative)` before the session closes. |
| `session.uid`, `session.home`, `session.tree` | The user's id, its home folder and the tree. The home folder is the user's own and is deleted when the session closes. To give the user inputs it can read and not change, keep them in a folder root owns outside the private paths and pass its path. To hand the user a folder of its own, such as a warm build cache or one writable folder inside a root-owned tree, copy or pick the folder and call `files.chown_tree(folder, session.uid, session.uid)`. |
| `session.close()` | Kills everything the user started, removes what it left in the shared folders and releases the user. `with` calls it. |

When `run` returns, no process the command started is left, unless a service of the same session is running. A command
stopped at `timeout` returns with `timed_out` set. A command cut short by the grading deadline raises
`DeadlineReached`, which ends the run as `on_deadline` says.

When a session closes, what its user still owns in the shared temporary folders (`/tmp`, `/var/tmp`, `/dev/shm`,
`/dev/mqueue` and `/run/lock`) is removed, together with its System V shared memory, semaphores and message queues,
so that nothing passes from one session to the next. The session's tree is kept, wherever it lies. A folder below a
folder of root's that other users cannot write to is never touched either. Read anything else the user wrote there
before the session closes, or take it over first with `files.chown_tree(folder, 0, 0)`.

### Sessions open at the same time

The cleanup at close keeps one session's leftovers from the next. It does nothing for two sessions that are open
together, as when a grader runs its cases in parallel. Those are separate users, so neither can read the other's
home, signal its processes or read a file it keeps private. They still share what every user of a container
shares: a file one of them leaves readable in `/tmp`, `/var/tmp` or `/dev/shm`, System V IPC objects and message
queues, the command lines in `/proc`, and the loopback network, on which one can reach a server the other runs.
Where a run of the submission must learn nothing from another run, either open the sessions one after the other,
or set `isolation = "namespaces"`.

With `isolation = "namespaces"` every session has those for itself:

- Its `/tmp`, `/var/tmp`, `/run/lock` and `/dev/shm` start empty and are gone when it closes. Root's own files in
  those folders are not seen either. The tree is always seen; `share=[folder, ...]` names other folders under
  them that the session must see as the grader does, such as one the grader made with `tempfile.mkdtemp()` for
  the session's output. Everything outside those folders is seen as before.
- It has its own System V IPC and message queues, and in `/proc` it sees its own processes only.
- It has its own loopback network and no other. The grader cannot reach a server inside it, and it cannot reach
  a service of the grader's or another container. A session that needs either is opened with
  `network="shared"`, which leaves it on the container's network; everything else stays its own.

The mode needs a verifier that may create namespaces: `SYS_ADMIN`, `NET_ADMIN` and `apparmor:unconfined` on the
`main` service of `tests/docker-compose.yaml`, which `verify sync` writes. It works on Harbor's Docker environment,
with Linux 5.8 or later; other sandbox providers differ in what they allow. The privileges go to the verifier
only, and the submission's code runs without any of them, as in the default mode. Where they are missing, opening
a session ends the run without a reward; the boundary is never quietly weaker. `Worker` does not run in
namespaces, and refuses to run in such a task.

Sessions may be used from several threads, one thread to a session. `submission_seconds` in the details is the time
during which any command or service of the submission was running, so sessions that overlap are not counted twice.

Once a session has owned a tree, the tree's repository and build files are the submission's. Run nothing as root in
that tree that reads settings from it, such as Git or a build tool: use another session, or `intake.apply_patch`
and `intake.restore`, which read none.

**`Result`**

| Field | Meaning |
|---|---|
| `returncode` | The exit status; negative for a signal; 127 or 126 when the program could not be run. |
| `stdout`, `stderr` | Bytes, each cut at `limits.output_bytes`. `text` is `stdout` decoded. |
| `timed_out` | The command was stopped at its timeout. A timeout so short that the command had not begun counts the same. |
| `truncated` | Standard output was longer than the cap. |
| `ok`, `failed` | `ok` is a zero exit status, not timed out and not truncated. |
| `wall_seconds`, `cpu_seconds`, `max_rss_bytes` | Measured by the grader from outside the command. They include the kit's launcher, which costs some tens of milliseconds and peaks at about 10 MiB, so a program smaller than that reads as about 10 MiB, whatever the grader's own size. A task that has to tell smaller programs apart measures them with a wrapper of its own. |

**`Limits(*, processes=4096, file_bytes=4 GiB, address_space_bytes=None, cpu_seconds=None, open_files=None, output_bytes=64 MiB)`**

`processes` counts every process and thread of the session's user. `file_bytes` caps any single file it writes,
which includes its captured output unless the command runs with `pipes=True`. Keep
`processes` below any cap the container itself puts on processes, or a fork bomb can use the container up and end the
run as a fault. A limit above the container's own is refused when the session opens.
`address_space_bytes` caps virtual memory per process; leave it unset for runtimes that reserve large address ranges,
such as Go, the JVM and Node. Total memory and total disk use are not limited by the kit; the container's own limits
apply.

## `verifier_kit.Service` and `verifier_kit.ready`

```python
from verifier_kit import ready
from verifier_kit.service import http

with session.service("./server --port 8080", ready=ready.port(8080), ready_timeout=60) as server:
    reply = http("GET", "http://127.0.0.1:8080/items", timeout=5)
```

**`session.service(command, *, ready=None, ready_timeout=60.0, env=None, cwd=None, pipe=False)`** starts a
long-running program behind the session's boundary. Entering the `with` block starts it and waits until it is ready;
leaving the block stops it and everything it started.

| Member | Does |
|---|---|
| `service.alive()` | Whether the program is still running. |
| `service.output()`, `service.errors()` | Standard output and standard error so far, and all there was once the service has stopped. |
| `service.stop()` | Stops it and returns a `Result`. Calling it again returns the same result. A service stopped before it had begun is stopped like any other. Its process group is killed at once; while another service of the session is still running, a process that left the group is killed when that one stops or the session ends. |
| `service.send(data, *, timeout=10)` | With `pipe=True`: writes to its standard input. |
| `service.readline(*, timeout=10, max_bytes=1 MiB)` | With `pipe=True`: one line of its standard output, without the newline. |
| `service.read(size, *, timeout=10)` | With `pipe=True`: exactly `size` bytes, for protocols framed by length. |
| `service.request(line, *, timeout=10)` | With `pipe=True`: sends one line and returns the next line it writes, within `timeout` in all. |

`ready` is any callable that takes the service and returns a bool. `verifier_kit.ready` has:

| Function | Ready once |
|---|---|
| `ready.port(number, host="127.0.0.1")` | A TCP connection to the port is accepted. |
| `ready.url(address, statuses=range(200, 400))` | A GET of the address answers with one of the statuses. |
| `ready.output(text)` | The text has appeared on standard output or standard error. |
| `ready.path(location)` | The path exists. |

**`http(method, url, *, body=None, headers=None, timeout=10.0, max_bytes=16 MiB)`** makes one HTTP request and returns
a `Response` with `status`, `headers` and `body`. `timeout` covers the whole exchange.

A service that exits or is not ready in time raises `NotReady`. A request that is refused or answers with too much
raises `ServiceError`, and one that runs out of time raises its subclass `ServiceTimeout`. All three import from
`verifier_kit` and are `Fail`s: unhandled, they end the run as a 0. Catch them where a slow or broken service should only
fail one check.

With `pipe=True` the channel is the program's own standard input and output. A driver that loads the submission's code
into its own process should keep the channel to itself: duplicate descriptors 0 and 1, point 0, 1 and 2 at
`/dev/null`, and only then import the submission, so that nothing the submission prints lands in the conversation.
Standard error is kept in a file and counts against the session's `file_bytes`.

## `verifier_kit.Worker`

```python
from verifier_kit import Worker

result = Worker().run(
    "python3 parse.py input.bin", files=[script, sample], stdin=b"", outputs=["out.json"], timeout_sec=10
)
```

One command on files copied into a fresh folder, as a fresh user that exists only for that call. It returns a
`WorkerResult` with `returncode`, `stdout`, `stderr` and `files`, the declared outputs read back as bytes. Links and
special files are refused on the way in and left out on the way back.

`Worker(*, private_paths=..., env={}, limits=Limits(), max_output_bytes=16 MiB)`: `private_paths` defaults to the
`private_paths` setting, `env` is added to a minimal environment, and `limits` are the same `Limits` a session takes.

`WorkerError` means the submission failed: it timed out, could not be copied in or wrote too much. Unhandled, it ends
the run as a 0. `WorkerSetupError` means the boundary failed, and ends the run without a reward. A file that cannot be
copied in counts as the submission's, so make sure the grader's own helper files exist before passing them.

Use `Worker` for scripts, small programs and parsers of risky files. Use `Session` when several commands share a
prepared folder, when the folder is too large to copy for each call, or when limits or measurements are needed.
A command run by `Worker` cannot reopen its standard streams by path; use a `Session` for scripts that write to
`/dev/stderr`. What a worker's user left in the shared temporary folders is removed after each call, as for a
session. A worker's `HOME` and `TMPDIR` hold its user's number, which has from five to ten digits, so the size of
its environment varies from call to call; take measurements that are compared with each other in sessions. A
worker's working folder lies under folders that its user cannot list, so a program that reads each
folder of its own path, as some glob implementations do, should run in a `Session`.

## `verifier_kit.run_as`

```python
from verifier_kit import run_as

run_as("postgres", "pg_ctl -D /var/lib/grader/data -l /var/log/grader/db.log -w start", timeout=120)
```

**`run_as(user, command, *, timeout, env=None, cwd=None, stdin=b"", check=True)`** runs one of the grader's own
commands as a system account of the verifier's image, and returns a `Result`. It is for programs of the grader's
that refuse to run as root, such as a database server. It is never for the submission's code.

- `user`: an account of the image other than root.
- `command`: a string runs under `/bin/sh -c`; a sequence runs as given.
- `env`: added to a minimal environment (`PATH`, `HOME`, `USER`, `LOGNAME`, and `LANG=C.UTF-8`). A program whose
  stored results depend on the locale should be told its locale in its own command or here: `initdb`, for one,
  fixes a database's sort order from it, so pass `--locale=C` or `env={"LANG": "C"}` for byte order. Nothing is inherited, so a key
  the verifier was given never reaches a server that the submission can query.
- `cwd`: defaults to the account's home folder.
- `check`: a command that fails, or does not finish within `timeout` seconds, raises `Fault`, since a failure of
  the grader's own program says nothing about the submission. With `check=False` the `Result` is returned as it is.
  Pass `check=False` for a command whose result depends on what the submission did, such as a query over data it
  wrote: a missing table is then the submission's failure, and the grader scores it, where `check` would end the
  run without a reward.

The private paths are closed before the command starts, so the account cannot read them. The command's output goes
to files, so a server it leaves running does not hold the grader; stop that server with another `run_as` call before
the grader ends.

## `verifier_kit.measure`

```python
from verifier_kit import measure

mine = measure.sample(session, "./bench", timeout=120, repeat=5, warmup=1)
```

**`measure.sample(session, command, *, timeout, repeat=3, warmup=0, **options)`** runs the command `warmup` times
unmeasured and `repeat` times measured, stopping at the first measured failure, and returns a `Measurement`:

| Member | Meaning |
|---|---|
| `results` | The measured runs. |
| `ok` | Every measured run succeeded. |
| `wall`, `cpu`, `max_rss` | The median over the runs of wall seconds, CPU seconds and peak resident bytes. |

Take a baseline in the same run on the same machine and compare ratios. Thresholds belong to the task.

## `verifier_kit.files`

Functions for root-run code that touches a tree the submission wrote or patched. Each takes a trusted `root` and a path
relative to it, and never follows a link below the root.

| Function | Does |
|---|---|
| `files.read(root, relative, *, max_bytes=64 MiB)` | Bytes of a regular file, or `None` for anything else. Over the cap raises `Fail`. |
| `files.status(root, relative)` | `lstat`, or `None` when absent or behind a link. |
| `files.regular_files(root, *, max_files=None, max_depth=64)` | Yields `(relative path, lstat)` for every regular file. |
| `files.write(root, relative, data, *, mode=0o644)` | Writes a file, replacing whatever stands in the way, links included. |
| `files.remove(root, relative)` | Removes a file, link or folder. |
| `files.copy(source, root, names=None)` | Copies regular files from a trusted folder over a tree. |
| `files.chown_tree(root, uid, gid, *, read_only=False, skip=())` | Gives a tree to one user without following links. With `read_only`, every other user may read it and enter its folders but not change it: `files.chown_tree(staged, 0, 0, read_only=True)` prepares one folder that several sessions run in. `skip` names entries directly below the root to leave alone. |
| `files.matches(path, patterns)`, `files.graded(path, graded_patterns, ignored_patterns=())` | Pattern matching as used for `graded` and `ignored`. |

## `verifier_kit.judge`

```python
from verifier_kit import judge

result = judge.ask(
    criteria, request=request, files=["/app/reply.md"], model="anthropic/claude-opus-5-5", samples=3
)
```

**`judge.ask(criteria, *, files, model, request=None, prompt=None, samples=1, guard=True, reasoning_effort="medium", timeout=300, reference=None)`**
asks a model whether the files meet each criterion, through rewardkit's judges. It needs the `harbor-rewardkit`
package in the verifier image, the model's credentials in `[verifier.env]` and a network policy that admits the
model's endpoint.

- `criteria`: sentences, each given one of three verdicts and named `criterion-1`, `criterion-2` and so on in the
  order given. `MET`: the evidence shows that the requirement holds. `UNMET`: it shows that it does not.
  `CANNOT_ASSESS`: evidence the judge needed was not given to it. Write each sentence so that it can be decided
  alone, and say in it which file or part of the work it concerns. A rewardkit `Criterion` object may be given in
  place of a sentence and keeps its own name and format.
- `request`: the text of what the work was asked to do, such as the task's instruction. The judge is told to grade
  the work alone and to give no credit for what only the request says. The default prompt needs it.
- `files`: the submission's files, or folders whose files are all shown. The judge is given copies of the regular
  files among them, read without following a link anywhere in their paths, so a link the submission made never
  shows the judge a file of the grader's. `reference` is the grader's own and is passed as it is.
- `prompt`: a file holding the task's own prompt. `{criteria}` marks where the criteria and the form of the reply
  go, and `{request}`, where the prompt has it, where the request goes. Without `prompt` the default prompt is
  used; `judge.default_prompt()` returns its text, the place to start a task's own from.
- `samples`: an odd number. A criterion is met where more than half the samples return `MET`; otherwise its verdict
  is the commoner of `UNMET` and `CANNOT_ASSESS`, and `CANNOT_ASSESS` where they tie.
- `guard`: also ask whether the work contains text addressed to the judge.

It returns a `Judgement`: `verdicts`, each with `name`, `met`, `cannot_assess`, `reasoning` and `votes`; `flagged`,
true when the work addressed the judge; and `warnings`. `reasoning` is the judge's citation of its evidence, taken
from the first sample that agrees with the verdict, and `votes` says which samples returned `MET`. A verdict with
`cannot_assess` set means evidence did not reach the judge: check that the files it names were collected before
treating it as unmet. A judge call that fails, or a reply that is not one of the three verdicts after rewardkit has
asked again, raises `Fault`.

## Errors

| Exception | Raised when | Unhandled, the run ends |
|---|---|---|
| `verifier_kit.Fail` | The submission caused it. Subclasses: `ServiceError`, `ServiceTimeout`, `NotReady`. | As a 0 with the reason. |
| `verifier_kit.DeadlineReached` | The grading deadline arrived. A `Fail`, so code that catches `Fail` catches it too. | As `on_deadline` says: a 0 by default, or without a reward. |
| `verifier_kit.Fault` | Grading could not be completed. Subclasses: `BoundaryError`, `ConfigError`. | Without a reward. |
| `verifier_kit.BoundaryError` | The boundary could not be set up, verified or cleaned up. | Without a reward. |
| `verifier_kit.WorkerError` | The submission failed inside a `Worker`. | As a 0. |
| `verifier_kit.WorkerSetupError` | A `Worker`'s boundary failed. | Without a reward. |

## What the verifier writes

All in `/logs/verifier/`:

| File | Holds |
|---|---|
| `reward.txt` | The reward as one number. Absent after a fault. |
| `reward.json` | `{"reward": ...}` plus any metrics. Absent after a fault. |
| `ctrf.json` | Every recorded check, in the Common Test Report Format. |
| `reward-details.json` | The outcome (`score` or `fault`), its reason, the checks that failed, what intake ignored, timings and the task's notes. |
| `test-exit-code.txt` | The exit status of `tests/test.sh`: 0 for a reward of 1, 1 for a lower reward, 2 for a fault. |

The verifier's log, `test-stdout.txt`, has one line per check and a last line with the reward or the fault.

## The capture folder

The collect step writes `/logs/artifacts/verifier-kit/` in the agent's container, and Harbor copies it to the same path in
the verifier.

| File | Holds |
|---|---|
| `capture.json` | The record: `verifier-kit` (the kit's version), `kind` (`patch`, `files` or `file`), `baseline`, `status` (`captured` or `refused`), `reason`, `stopped` (`user`, `all` or `none`), `bytes` and `sha256` of the patch or archive, and `files`, the number of entries in the archive. |
| `patch.diff` | For `patch`: the output of `git diff --binary --cached --no-renames <baseline> -- <graded paths>` after `git add -A` of those paths, computed in a fresh repository. A Git repository of its own inside the graded paths is not part of the change; `collect.log` names it. |
| `gitignored.list` | For `patch`: the new files matching the `graded` patterns that the repository's `.gitignore` files kept out of the change, each name ended by a zero byte, up to 256 KiB. |
| `files.tar` | For `files` and `file`: a plain tar archive of the graded entries, with names relative to `root` (for `file`, the one file under its own name). Absent when nothing was delivered. |
| `collect.log` | What the capturing commands wrote to standard error. |

`verify capture` writes the same folder on any machine, from a patch or a delivery already at hand. To regrade a trial
recorded before the task used the kit, write it to `artifacts/logs/artifacts/verifier-kit/` in a copy of the trial folder,
then run `harbor trial regrade` on the copy.

A trial collected while the kit was called Vision has its capture in `/logs/artifacts/vision/`. The grader reads it
from there when the folder above holds no record, so such a trial can still be regraded.

## What the agent's image needs

Nothing of the kit is installed there. The collect step is a POSIX shell script and uses `tar`, `head`, `wc`, `cut`,
`tr`, `mv`, `rm`, `mkdir`, `cat`, `id`, `grep` and `sleep`; `sha256sum` when present; `git` for `intake = "patch"`;
and, when the agent does not run as root, one of `setpriv`, `runuser` or `su` to act as the agent's user.

Where the agent has its own user, the step reads the agent's work as that user, so it captures only what the agent
could read, and what it runs as root it takes from `/usr/sbin`, `/usr/bin`, `/sbin` and `/bin` only. It makes the
capture folder after the agent's processes are frozen.

When the agent runs as root, it could have written anything in its container, the capture folder included, and its
processes cannot be told apart from the system's. The default there is `stop = "none"`. A process the agent left
running could then remove the record after the collect step wrote it, which ends the run as a fault and not as a 0.
Where the agent's container runs on Docker and nothing in it must keep running after the agent, `stop = "all"`
closes that.
