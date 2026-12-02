# Worker checkout and shutdown

[WorkerHandoff.tla](WorkerHandoff.tla) models the handoff in deadpool PR #460.
It starts after the first job produces a result and the runner dequeues a
second job. The first worker is still returning. The other worker slot can
be vacant or held indefinitely by a direct checkout. This boundary matters
because draining the submission queue can no longer find the second job.

## Reproduce the checks

From this directory, set `TLA_JAR` to the absolute path of the official
`tla2tools.jar`. These configurations were checked with TLC 2.19 from the
[TLA+ tools v1.7.4 release](https://github.com/tlaplus/tlaplus/releases/tag/v1.7.4).

```sh
java -cp "$TLA_JAR" tlc2.TLC -config Fixed.cfg WorkerHandoff.tla
java -cp "$TLA_JAR" tlc2.TLC -config OldReturn.cfg WorkerHandoff.tla
java -cp "$TLA_JAR" tlc2.TLC -config OldShutdown.cfg WorkerHandoff.tla
```

| Configuration | Expected result |
| --- | --- |
| `Fixed.cfg` | All checks pass for the handoff in `ee064aa`. TLC explores 870 distinct states. |
| `OldReturn.cfg` | `CheckoutProgress` fails for `5843330`. The open pool has a free slot, the first return stalls, and the second task can wait forever. Even repeated notifications can take it straight back to sleep. |
| `OldShutdown.cfg` | `SendAfterSweepWasTargeted` fails for `5843330`. The second task is absent from the snapshot. Its dispatcher can send the job after the cancellation pass misses its worker. |

The historical runs exit with a nonzero status and print counterexamples.
TLC can choose different traces. The configurations disable its default
deadlock check because an idle pool, a finished job, and an externally held
worker can all legitimately stay in the same state forever. The temporal
properties check progress exactly where the protocol requires it.

## What to compare with the Python code

| TLA+ actions | Implementation boundary |
| --- | --- |
| `Checkout`, `Notify`, `Expire` | `get_process` rechecks capacity after waking. The deadline survives a notification. A checkout at full capacity waits for a worker or hard shutdown. |
| `FinishReturn` | `done_with_process` can put the worker back or fail. Its `finally` wakes checkouts in either case. The model combines the return outcome and its notification. |
| `Claim`, `Send`, `PublishPid`, `ObserveJob` | In `run_task`, selection, registration under the workers lock, the first successful pipe write, and public PID publication admit different interleavings. The older revision registered the future after publishing its PID. |
| `Complete`, `Release` | The dispatch thread settles a pending future before releasing its claim. A completed future can still be in the snapshot. |
| `BeginShutdown`, `ShutdownWake`, `TakeSnapshot` | `shutdown` sets the cutoff, wakes checkouts, then snapshots the future and its worker identity under the workers lock. |
| `CancelCaptured`, `FinishSweep`, `WorkerExits` | Outside the lock, the shutdown thread calls `fut.cancel()`, then requests termination of the captured worker. The process can exit later. |

In an open pool, checkout gives the returning worker its reuse grace before
starting a new worker. If the return stalls and a slot is free, checkout
eventually proceeds. Graceful shutdown lets a dequeued task dispatch when
capacity permits. The three modes other than `wait=False, cancel_futures=True`
share this graceful path for the task modeled here.

Hard shutdown closes the claim gate and settles the dequeued future even at
capacity. If the claim is still outstanding at the snapshot, the sweep must
target that exact worker. The shutdown thread cancels a captured future that
is still pending, even while the dispatcher is paused before its first write.
A future that completed first keeps its result. A worker targeted by the
sweep can still accept a write before it exits.

## Model limits

A continuously enabled dispatcher or shutdown step eventually runs. An armed
deadline eventually expires while the pool stays open. The first return may
remain stalled forever, and user code may run forever after dispatch.
Graceful progress therefore ends at a successful send. The 250 ms duration,
OS scheduling latency, and job completion times belong to the Python tests.

The registry and snapshot track the second task, whose caller retains its
future. The historical weak set could also contain the first task's future
if its caller retained it. The model omits kills through that earlier future.
The missed dispatch can occur with a fresh worker, whose PID the first future
never held.

Each selected slot denotes one process identity for this handoff. Worker exit
after a kill request is optional. `Send` represents a write that can deliver
the job. Signal timing, PID reuse, and bytes already in a pipe are outside the
model. `DetectDeath` summarizes observing a dead worker and unwinding dispatch,
including a retry rejected by the closed gate.
The model covers one dequeued dispatcher with the idle timer enabled. It
does not explore arbitration among several simultaneous checkouts.
