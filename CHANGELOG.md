# Changelog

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
