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
| `Fixed.cfg` | All checks pass for the handoff in `ee064aa`. TLC explores 637 distinct states. |
| `OldReturn.cfg` | `CheckoutProgress` fails for `5843330`. The open pool has a free slot, the first return stalls, and the second task can wait forever. Even repeated notifications can take it straight back to sleep. |
| `OldShutdown.cfg` | `NoSendAfterSweep` fails for `5843330`. Checkout selects a worker, shutdown snapshots an empty registry and finishes its cancellation pass, then dispatch sends the job. |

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
| `BeginShutdown`, `ShutdownWake`, `TakeSnapshot`, `FinishSweep` | `shutdown` sets the cutoff, wakes checkouts, snapshots claimed workers under the lock, and kills the captured processes outside the lock. A claim that wins before the cutoff can still send before its worker is stopped. |

The fixed configuration checks that a dispatcher cannot claim after the hard
cutoff, that the snapshot contains the identity of every outstanding claim,
and that a successful first send cannot occur after the sweep. It also checks
that a spare slot suffices for checkout, that hard shutdown settles the
dequeued task even at capacity, and that graceful shutdown lets it dispatch
when capacity permits. For this already-dequeued task, the three shutdown
modes other than `wait=False, cancel_futures=True` share the graceful path.

## Model limits

A continuously enabled dispatcher or shutdown step eventually runs. An armed
deadline eventually expires while the pool stays open. The first return may
remain stalled forever, and user code may run forever after dispatch.
Graceful progress therefore ends at a successful send. The 250 ms duration,
OS scheduling latency, and job completion times belong to the Python tests.

Each selected slot denotes one process identity for this handoff. A kill
takes effect in `FinishSweep`, and `Send` represents a write that can deliver
the job. Signal delivery latency, kill failures, PID reuse, and bytes already
in a pipe are outside the model. `DetectDeath` summarizes observing a dead
worker and unwinding dispatch, including a retry rejected by the closed gate.
The model covers one dequeued dispatcher with the idle timer enabled. It
does not explore arbitration among several simultaneous checkouts.
