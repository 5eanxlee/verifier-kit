# Changelog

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
