# Concepts

- [Where Vision sits](#where-vision-sits)
- [A trial, step by step](#a-trial-step-by-step)
- [The boundary](#the-boundary)
- [Three outcomes](#three-outcomes)
- [Taking in the agent's work](#taking-in-the-agents-work)
- [Judging outside](#judging-outside)
- [What stays in the task](#what-stays-in-the-task)
- [Limits](#limits)

## Where Vision sits

```
Harbor   runs the trial: containers, the agent, copying declared files to the verifier, reading the reward
Vision   the parts of grading that are the same for every task
Task     its inputs, how to drive its program, what counts as correct
```

One test decides what belongs in Vision: would tasks about different programs, in different languages, use it
unchanged?

| In Vision | In the task |
|---|---|
| Run a command as a throwaway user, under limits, and kill everything it started | The command: `go test`, `cargo build`, `npm start` |
| Capture the agent's work and apply it to a clean copy | Which paths are graded |
| Write the reward; tell a grader fault from an agent failure | What counts as a pass |
| Start a server, wait until it answers, stop it | What to ask it |
| Measure time and memory from outside the program | The thresholds |

Anything tied to one language, tool, protocol or file format stays out: parsers of one test runner's output, scans of
one language's source, protocol clients, instruction counters, browsers, simulators. A task keeps that code, or a
family of sibling tasks shares it among themselves on top of Vision.

## A trial, step by step

Vision assumes Harbor's separate verifier: the grader runs in its own container and receives only what the task
declares.

1. **The agent works** in its container. Nothing of Vision is there.
2. **The collect step runs** in the agent's container once the agent has finished. It freezes the agent's processes,
   captures the work and writes a record, `capture.json`, into `/logs/artifacts/vision/`. Vision generates this step
   from the task's settings.
3. **Harbor copies the declared artifacts** to the verifier container and stops the agent's container.
4. **The grader runs** as root in the verifier container. `vision.grade` verifies the boundary, calls the task's
   grader function, and only when that function has returned and every session is closed does it write the outcome.

## The boundary

The verifier container holds two things the agent's code must never reach: the tests with their expected values, and
the folder where the reward is written. The boundary keeps them apart from any code the agent wrote.

Code run through `Worker`, `Session` or `Service`:

- runs as a fresh user that exists only for that worker or session, with an id no other account has;
- cannot read or write the private paths, which are closed to every user but their owner before anything starts;
- has no privileges and cannot gain any: the kernel's no-new-privileges flag is set, so setuid programs give it
  nothing;
- gets a minimal environment and none of the grader's variables;
- runs under a time limit set by the grader, a limit on processes and threads, and a limit on file size;
- writes its output to files the grader holds, not to pipes, so a process that keeps a stream open cannot stall the
  grader.

Before each command starts, a small launcher running as the new user checks all of this from the inside and refuses to
continue otherwise. When a command, a session or its last running service ends, every process of that user is killed by
a helper running as the same user, where the kernel signals all of them at once, and the grader then confirms from the
process table that none is left. A process that detached itself, changed its session or hid behind a chain of exited
parents is killed like any other.

If the boundary cannot be set up, verified or cleaned up, the run ends without a reward. It is never scored as a 0,
because the failure says nothing about the agent's work.

`Worker`, `Session` and `Service` differ only in shape:

| | Use it for |
|---|---|
| `Worker` | One command on a few files copied into a fresh folder. Scripts, small programs, parsers of risky files. |
| `Session` | Several commands in one prepared folder: build, then test, then measure. Repositories and large deliverables. |
| `Service` | A program that keeps running while the grader talks to it, over HTTP or over its standard streams. |

## Three outcomes

A grading run ends in exactly one of three ways.

| Outcome | When | What is written |
|---|---|---|
| A score | The grader finished and decided | `reward.txt` and `reward.json`: 0 or 1, or a number between for a continuous task |
| A 0 with its reason | The agent caused the run to end early: its change does not apply, its build fails, its program hangs, its capture was refused | The same files with 0, and the reason in `reward-details.json` |
| No reward | The grader could not finish: the boundary failed, the capture never arrived, the grader's own code raised | No reward file. Harbor records the trial as an error |

The difference between the second and third rows matters for training: an agent's failure is a signal, a grader's
failure is noise. Vision keeps them apart by construction. Every error it raises because of something the submission
did derives from `Fail`; every error about the grader or the boundary derives from `Fault`. An unhandled one ends the
run the right way, and any other exception counts as the grader's fault.

A grader's own code can blur the line in one place: when it parses what the submission produced. A malformed report
is the submission's doing, but a `json.loads` that raises looks like a grader bug. Wrap such code in
`outcome.blame("the report is not valid JSON")`.

`outcome` is the only code that writes the reward, and it writes nothing until the grader function has returned and
every session is closed and confirmed empty. A decision made while a session is still open therefore cannot be
overtaken by a process the submission left behind.

## Taking in the agent's work

The task declares what is graded; Vision captures and delivers it.

**A change to a repository** (`intake = "patch"`). The collect step computes the difference between the baseline
commit and the agent's working tree, for the graded paths only. It does so in a fresh repository that borrows the
agent's objects, so no setting the agent left in its own repository takes effect, and as the agent's user, so nothing
the agent planted runs with more rights than the agent had. In the verifier, `intake.apply()` applies the change to a
clean checkout as a throwaway user, then puts back every path outside the graded ones. Files of that checkout that
Git ignores, such as installed dependencies, are the grader's own and stay untouched.

**Delivered files** (`intake = "files"`, or `"file"` for a single file). The collect step packs the graded paths
under `root` into one archive and refuses a delivery over the task's size limit. Leftovers beside the graded paths,
such as scratch files or installed dependencies, are not packed and do not count. In the verifier, `intake.files()`
removes whatever the image held at `root`, unpacks the archive there as a throwaway user and keeps exactly the entries
on the graded paths. Links that point outside and special files are left out, never followed.

**A snapshot from a side service.** A `[[metadata.vision.snapshot]]` entry names a command for Harbor to run in the
side service's own container after the agent's container has stopped, and the file it writes. The agent cannot reach
that container's files.

Three rules hold for all of them:

- **Stop first.** Where the agent runs as its own user, the collect step freezes every process of that user and
  confirms it before capturing, so nothing can change the work while it is being captured. The processes are frozen,
  not killed, because the process that keeps the container running may belong to the same user.
- **Refuse out loud.** When the submission makes a capture impossible, the collect step records a refusal with its
  reason, and the run scores 0. A missing record can then only mean the collect step itself failed, which is a fault.
- **Ignore, don't punish.** Only the graded paths count. A scratch file, a helper script or an edit elsewhere is put
  back or left out and listed in the details. It is never scored as tampering.

Where a task's agent runs as root, the agent could have written anything in its container, including the capture
record, and its processes cannot be told apart from the system's. The default there is to stop nothing. The grader's
own checks in the verifier are what protect such a task: it applies and filters the capture itself, whatever the
record says.

## Judging outside

One rule matters more than any mechanism: **decide the verdict outside the agent's process.**

Anything that shares a process with the agent's code can be reached by that code: a check, a printed result, a secret.
This is true in every language. So the agent's code, or a small driver the task links to it, should only *report what
it observed*, and the grader should compare that with expected values the process never holds.

```python
with Session(tree) as run:
    result = run(["./driver", "--case", case.name], stdin=case.input, timeout=30)
outcome.check(case.name, result.ok and result.stdout == case.expected)
```

The same holds for measurements. A duration or a counter that the submission reports about itself is its own word;
`Result` carries time and memory as the operating system accounted them.

A project's own test suite, reused as it is, is the one case that cannot be moved outside: its checks are compiled or
loaded together with the code they test. Treat such a suite as a guard only. It may take the reward away when the
agent broke something that used to work; it should never be what grants the reward. Read its results from the test
framework's ordinary report and use `outcome.expect` so that a test that did not run counts as failed. Vision provides
no channel for verdicts announced from inside the agent's process.

## What stays in the task

- The inputs, scenarios and expected values.
- The driver that exercises the agent's code, and the commands that build and run it.
- The reading of one tool's output: a test runner's report, a compiler's diagnostics, a profiler's counts.
- Thresholds, tolerances and the comparison itself.
- Rules about the solution that the instruction states, such as a forbidden dependency.

## Limits

- **Memory and disk in total.** Vision limits processes, file size and time. It does not cap a session's total memory
  or disk use; the verifier container's own limits apply. `address_space_bytes` caps virtual memory per process and
  does not suit runtimes that reserve large address ranges.
- **Root agents.** The stop-first guarantee needs an agent that runs as its own user. With a root agent, a process it
  left running can also remove the capture record, which turns a 0 into a fault; `stop = "all"` closes that where
  the container runs on Docker.
  A root agent can also make the capture impossible, for example by removing the folder Harbor starts its commands
  in; the run then ends without a reward, and whether such a trial counts as a failure is for whoever reads the
  results to decide.
- **Reused test suites.** As above: a guard, not a verdict.
- **The tree after a session.** A session's user owned the tree, its repository included. Nothing that reads
  settings from the tree, such as Git or a build tool, should then run there as root.
- **Small measurements.** Time and peak memory include the kit's launcher: some tens of milliseconds, and about
  12 MiB below which peak memory cannot read.
- **Repositories inside a repository.** A change is captured with Git, which leaves out a folder that is a
  repository of its own.
- **The verifier's own image.** Vision cannot protect secrets that a task leaves readable outside the private paths.
  Keep hidden material under `/tests`, or add its folder to `private_paths`.
- **One machine's clock.** Time measured in a busy container varies between runs. Compare with a baseline taken in the
  same run, and leave margins.
- **Platform.** The boundary needs root in a Linux container whose bind mounts enforce file permissions. The kit's
  own Python must be runnable by the session's user, so a task that locks every other program away has to leave
  the interpreter open.
- **Terminals.** A command's standard streams are files, or pipes for a service. A program that needs a terminal is
  given one by the task's own launcher, run as the session's command.
