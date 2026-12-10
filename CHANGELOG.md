# Changelog

## 2.4.0 (2026-12-10)

- `Session.run` takes `pipes=True`, which makes the command's standard input, output and error pipes instead of
  files. The command then cannot seek in them, learn how much input is to come or change what it has written, and
  `Limits.file_bytes` does not count what it writes to them, so `Limits(file_bytes=0)` forbids every file while
  the output is still captured. Files remain the default.
- Peak memory no longer follows the grader's own size. The kernel counts a process's peak from the size its parent
  had when it was started, so every command read at least as large as the grader that started it, and a check on a
  smaller program compared nothing. Each command is now started by a small helper, and reads from about 10 MiB up
  whatever the grader holds. A reading that the grader's size had hidden is lower than before, so check any
  threshold that was set on such readings. Starting a command takes about 3 ms longer under a small grader, and
  no longer under a large one; CPU time is a few milliseconds less for each command, since one interpreter start
  is no longer counted.
- A command's working directory is entered by the session's user, after root has been given up. It was entered as
  root, which follows a link the user has put in the directory's place, so a command could start inside a folder
  under a private path. A directory that cannot be entered now fails the command with exit status 126; it ended
  the run without a reward. A grader that ran a session's commands in a folder under a private path has to move
  that folder out.
- A command or a service that the kit stops before it has begun is stopped like any other. A timeout of a few
  milliseconds, a deadline that leaves as little, or a service stopped at once ended the run without a reward,
  because the kit took the stopped start for a boundary that could not be established. The same holds for a
  command that a signal ends as it starts while a service of the session is running, whose processes are the same
  user's.
- `service.output()` and `service.errors()` stay readable after the service has stopped. They raised `ValueError`.
- Sessions no longer need `os.pidfd_open`, which standalone builds of Python before 3.12.9 lack. Every command
  failed there with `AttributeError`.
- The command and its process group are ended by the helper that started it, which still holds them, so a signal
  can no longer reach a process number that has passed to another process.
- A relative `cwd` is taken from the grader's working directory in every mode. In a session with namespaces it was
  taken from the root.

## 2.3.1 (2026-12-08)

- The environment a session gives a command has the same size in every session. `HOME` and `TMPDIR` held the
  session's user number as it is written, with five to ten digits, so the environment's size, and with it where a
  program's stack begins, varied between sessions. A count of instructions taken in two sessions could differ by
  about a thousandth for the same work. The home's folder is now named by the number padded to ten digits.

## 2.3.0 (2026-12-08)

- `outcome.observations` compares the lines a run wrote with the lines the grader expected, exactly, in order and
  completely, and records one check. It is for a harness that has to share a process with the submission: the
  harness prints what it observed and decides nothing, and the grader, which alone holds the expected lines,
  compares. With a marker, only marked lines are observations.

## 2.2.0 (2026-12-08)

- The new setting `isolation = "namespaces"` gives each session its own temporary folders, shared memory, message
  queues, view of the running processes and loopback network, so that two sessions open at the same time share
  none of them. `Session` takes `share=` for folders under `/tmp` that it must still see, and `network="shared"`
  for a server the grader has to reach. The mode needs a verifier with `SYS_ADMIN`, `NET_ADMIN` and
  `apparmor:unconfined`, which `verify sync` grants in `tests/docker-compose.yaml`; the new rule
  `verifier-kit/isolation` checks it. The default, `"users"`, is unchanged.
- A session's home is now `/run/verifier-kit/<uid>/home`. Every folder above it can be listed by the session's
  user, so a program that reads each folder of its own path, as some glob implementations do, works under the
  home. It was under folders the user could pass through but not list.
- The documents now say what sessions open at the same time share without namespaces, that `run_as` sets
  `LANG=C.UTF-8` and what that means for a program such as `initdb`, and how to read a tree that may hold links
  without following them.
- An error while a session's folders are removed ends the run without a reward, as other failures to close do.

## 2.1.0 (2026-12-08)

- A run that reaches its deadline scores 0, whichever code was running, and the reason says which. The new setting
  `on_deadline = "error"` ends such a run without a reward instead. In 2.0.0 a deadline scored 0 only while the
  submission was running and was a fault otherwise.
- `deadline_sec` defaults to the task's `[verifier].timeout_sec` less 60 seconds, so that the grader writes an
  outcome before Harbor stops the verifier. It had no default.
- The new setting `allow_symlinks = false` refuses symbolic links: a change or a delivery that puts one on the graded
  paths scores 0. The default keeps links that stay inside the tree and drops those that leave it, as before.
- `DeadlineReached` is importable from `verifier_kit` without loading the session module.
- The documentation is published at <https://5eanxlee.github.io/verifier-kit/>, with `llms.txt` and an MCP server
  that searches and reads it. Neither is part of the wheel.
- A shared memory segment that another process still holds when a session closes no longer ends the run without
  a reward. It is removed, and the kernel lists it only until that process lets go.
- `verifier-kit/no-privilege-code` also finds `su <account> <options> -c` and `su` given as a list of arguments.

## 2.0.0 (2026-12-08)

The kit is renamed from Vision to verifier-kit, and seven faults of 1.1.0 are fixed.

**The new name**

- The package is `verifier_kit`, the command is `verify`, the settings table is `[metadata.verifier-kit]`, and the
  kit's parts of a task are `tests/verifier-kit/`, `tests/verifier-kit.json` and the blocks marked `verifier-kit:`.
  The capture folder is `/logs/artifacts/verifier-kit/`, the rules are named `verifier-kit/...`, and the variables
  that redirect the grader for tests are `VERIFIER_KIT_CONFIG` and `VERIFIER_KIT_REWARD_DIR`.
- `verify update` moves a task from the earlier name: the settings table, the generated parts, the kit's folder and
  the imports in the task's Python files. It lists whatever else in the task still says "vision".
- A capture taken under the earlier name, in `/logs/artifacts/vision/`, is still read, so a trial collected by 1.x
  can be regraded.

**Fixes**

- The collect step no longer leaves new files out of a change. With an `ignored` pattern that did not start with the
  graded folder, such as `**/*.pyd` beside `src/**`, `git add` in Git 2.24 to 2.49 added no new file at all.
  `git add` is now given the graded patterns alone, and the exclusions are applied by `git diff`.
- New files on the graded paths that the repository's `.gitignore` keeps out of a change are recorded in the capture
  as `gitignored.list` and listed in the details as `gitignored_paths`.
- A deadline that arrives while a service of the submission is running ends the run as a 0, also when the grader's
  own code is what is waiting. A running service's time counts as the submission's, and `submission_seconds` no
  longer counts overlapping commands and services twice.
- `intake.apply()` puts back a graded path that the change turned into a link to somewhere outside the tree, and
  lists it, as files intake already left such links out.
- When a session closes, and after each `Worker` call, what its user still owns in `/tmp`, `/var/tmp`, `/dev/shm`,
  `/dev/mqueue` and `/run/lock` is removed, together with its System V IPC objects. The session's tree is kept. A
  grader that read such a file after the session closed must now read it before.
- The `entry-point` rule requires that `tests/test.sh` leads to the file that calls `grade()`, and `verify init` says
  so when it keeps a task's own `test.sh` that does not.
- The `no-privilege-code` and `reward-written-by-kit` rules read the scripts under `tests/` only, so a `Dockerfile`'s
  build steps and plain text are no longer flagged, and `su <account> -c` is now recognised.

**Added**

- `run_as(user, command, ...)` runs a program of the grader's own, such as a database server that refuses to run as
  root, as a system account of the image, with the private paths closed and nothing inherited from the grader's
  environment.

## 1.1.0 (2026-12-07)

- The default judge prompt is rewritten: what the judge receives, how to decide, criteria that guard against an
  error, and the verdicts, with the request shown above the criteria.
- `judge.ask` asks for one of three verdicts, MET, UNMET or CANNOT_ASSESS, instead of yes or no. A reply outside the
  three is asked for again and then a fault. `Verdict.cannot_assess` is the judge's own verdict, no longer a prefix
  of its reasoning.
- `judge.ask` takes `request`, the text of what the work was asked to do. The default prompt needs it; a task's own
  prompt shows it with a `{request}` placeholder.
- With several samples, a criterion is met where more than half return MET; otherwise it is the commoner of UNMET
  and CANNOT_ASSESS.

## 1.0.0 (2026-12-07)

The first release.

- `Worker`, `Session` and `Service` run a submission's code as a throwaway unprivileged user behind one boundary:
  private paths closed, no privileges to gain, a minimal environment, limits on time, processes and file size, and
  every process killed and confirmed dead afterwards.
- `intake` and a generated collect step capture the agent's work as a change to a repository, as a delivered folder
  or file, or as a snapshot from a side service, and hand it to the grader with everything outside the graded paths
  put back or left behind.
- `outcome` and `grade` decide and write the outcome: a score, a 0 with its reason, or no reward after a fault.
- `measure` reports wall time, CPU time and peak memory taken from outside a command.
- `judge` asks a model through rewardkit's judges, with a default prompt.
- `files` reads and writes trees the submission shaped without following links.
- The `vision` command adds the kit to a task, regenerates the generated parts, merges template updates, checks
  tasks against the kit's rules and writes a capture folder by hand; the same rules are available to `harbor lint`.
- A self-check verifies the boundary when the first session opens, before any of the submission's code runs.
