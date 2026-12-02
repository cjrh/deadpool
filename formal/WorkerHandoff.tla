--------------------------- MODULE WorkerHandoff ---------------------------

CONSTANTS Revision, AllowShutdown
ASSUME Revision \in {"5843330", "ee064aa"}
ASSUME AllowShutdown \in BOOLEAN
Fixed == Revision = "ee064aa"

(* Start just after the runner dequeues the second job. The first job has
   produced its result. Its worker may stall forever in done_with_process.
   The second slot is vacant or held by a direct checkout for the whole run. *)
Slots == {"warm", "spare"}
None == "none"
Pending == {"checkout", "waiting"}
Outstanding == {"claimed", "sent", "published", "running", "releasing"}

VARIABLES workers, pc, selected, registered, publicPid, timer, future,
          stop, snapshot, killTarget
handoff == <<workers, pc, selected, registered, publicPid, timer>>
shutdown == <<stop, snapshot, killTarget>>
vars == <<handoff, future, shutdown>>

Init ==
    /\ workers \in [Slots -> {"vacant", "held", "returning"}]
    /\ workers["warm"] = "returning"
    /\ workers["spare"] \in {"vacant", "held"}
    /\ pc = "checkout" /\ future = "pending"
    /\ selected = None /\ registered = None /\ publicPid = None
    /\ timer = "off" /\ stop = "open" /\ snapshot = None /\ killTarget = None

HardCutoff == stop \in {"closingHard", "hard", "snapshotTaken", "cancelAttempted", "swept"}
Idle == {w \in Slots : workers[w] = "idle"}
Vacant == {w \in Slots : workers[w] = "vacant"}
Returning == workers["warm"] = "returning"

(* get_process under _checkout_lock. With one dispatcher, a returning worker
   is unclaimed. Selecting a slot means checking out or starting a worker. *)
Checkout ==
    /\ pc = "checkout"
    /\ IF Fixed /\ HardCutoff THEN
           /\ pc' = "done" /\ future' = "cancelled"
           /\ UNCHANGED <<workers, selected, timer>>
       ELSE LET mayGrow == ~Returning \/ (Fixed /\ (timer = "expired" \/ stop # "open"))
                eligible == IF Idle # {} THEN Idle ELSE IF mayGrow THEN Vacant ELSE {}
            IN /\ UNCHANGED future
               /\ IF eligible # {} THEN
                      /\ \E w \in eligible :
                             /\ selected' = w
                             /\ workers' = [workers EXCEPT ![w] = "busy"]
                      /\ pc' = "selected"
                      /\ UNCHANGED timer
                  ELSE
                      /\ pc' = "waiting"
                      /\ timer' = IF Fixed /\ Vacant # {} /\ timer = "off"
                                   THEN "armed" ELSE timer
                      /\ UNCHANGED <<workers, selected>>
    /\ UNCHANGED <<registered, publicPid, shutdown>>

Wake == IF pc = "waiting" THEN "checkout" ELSE pc

(* A successful return supplies an idle worker. A failed return still wakes
   checkout to reconsider capacity. Neither outcome is assumed to occur. *)
FinishReturn ==
    /\ Returning
    /\ \E outcome \in {"idle", "vacant"} :
           workers' = [workers EXCEPT !["warm"] = outcome]
    /\ pc' = Wake
    /\ UNCHANGED <<selected, registered, publicPid, timer, future, shutdown>>

(* Notifications can occur before the absolute deadline. Waking and checking
   again leaves an armed timer armed. No wall-clock duration is modeled. *)
Notify ==
    /\ pc = "waiting"
    /\ pc' = "checkout"
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, future, shutdown>>

Expire ==
    /\ pc \in Pending /\ timer = "armed"
    /\ timer' = "expired" /\ pc' = Wake
    /\ UNCHANGED <<workers, selected, registered, publicPid, future, shutdown>>

(* run_task after get_process returns. In the fix this decision and recording
   the actual process identity share _workers_lock with the shutdown cutoff. *)
Claim ==
    /\ pc = "selected"
    /\ IF Fixed /\ HardCutoff THEN
           /\ pc' = "done" /\ future' = "cancelled"
           /\ workers' = [workers EXCEPT ![selected] = "idle"]
           /\ UNCHANGED registered
       ELSE
           /\ pc' = "claimed"
           /\ registered' = IF Fixed THEN selected ELSE None
           /\ UNCHANGED <<workers, future>>
    /\ UNCHANGED <<selected, publicPid, timer, shutdown>>

(* A successful first pipe write can start user code. The only interlock
   here is whether the process lives. Sending does not consult the cutoff. *)
Send ==
    /\ pc = "claimed" /\ workers[selected] = "busy"
    /\ pc' = "sent"
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, future, shutdown>>

PublishPid ==
    /\ pc = "sent"
    /\ publicPid' = selected /\ pc' = "published"
    /\ UNCHANGED <<workers, selected, registered, timer, future, shutdown>>

ObserveJob ==
    /\ pc = "published"
    /\ registered' = IF Fixed THEN registered ELSE publicPid
    /\ pc' = "running"
    /\ UNCHANGED <<workers, selected, publicPid, timer, future, shutdown>>

Complete ==
    /\ pc = "running" /\ workers[selected] = "busy"
    /\ pc' = "releasing"
    /\ future' = IF future = "pending" THEN "finished" ELSE future
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, shutdown>>

Release ==
    /\ pc = "releasing"
    /\ pc' = "done"
    /\ registered' = IF Fixed THEN None ELSE registered
    /\ workers' = IF workers[selected] = "dead" THEN workers
                  ELSE [workers EXCEPT ![selected] = "idle"]
    /\ UNCHANGED <<selected, publicPid, timer, future, shutdown>>

(* The three non-hard modes have the same behavior for this dequeued job.
   Notification, cancellation snapshot, and processing it are distinct. *)
BeginShutdown ==
    /\ AllowShutdown /\ stop = "open"
    /\ stop' \in {"closingGracefully", "closingHard"}
    /\ UNCHANGED <<handoff, future, snapshot, killTarget>>

ShutdownWake ==
    /\ stop \in {"closingGracefully", "closingHard"}
    /\ stop' = IF stop = "closingHard" THEN "hard" ELSE "graceful"
    /\ pc' = IF Fixed THEN Wake ELSE pc
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, future, snapshot, killTarget>>

TakeSnapshot ==
    /\ stop = "hard"
    /\ snapshot' = registered /\ stop' = "snapshotTaken"
    /\ UNCHANGED <<handoff, future, killTarget>>

(* shutdown calls fut.cancel() outside the lock. A completed future keeps
   its result, and a paused dispatch thread need not run for cancellation. *)
CancelCaptured ==
    /\ stop = "snapshotTaken" /\ snapshot # None
    /\ future' = IF future = "pending" THEN "cancelled" ELSE future
    /\ stop' = "cancelAttempted"
    /\ UNCHANGED <<handoff, snapshot, killTarget>>

FinishSweep ==
    /\ (stop = "cancelAttempted" \/ (stop = "snapshotTaken" /\ snapshot = None))
    /\ killTarget' = snapshot
    /\ stop' = "swept"
    /\ UNCHANGED <<handoff, future, snapshot>>

(* kill_tree requests termination. The worker may exit later, or the kill
   may fail. Neither cancellation nor finishing the sweep requires exit. *)
WorkerExits ==
    /\ killTarget # None /\ workers[killTarget] # "dead"
    /\ workers' = [workers EXCEPT ![killTarget] = "dead"]
    /\ UNCHANGED <<pc, selected, registered, publicPid, timer, future, shutdown>>

DetectDeath ==
    /\ pc \in {"claimed", "sent", "published", "running"}
    /\ workers[selected] = "dead"
    /\ pc' = "releasing"
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, future, shutdown>>

Dispatch == Checkout \/ Claim \/ Send \/ PublishPid \/ ObserveJob \/ DetectDeath \/ Release
Next == Dispatch \/ Complete \/ FinishReturn \/ Notify \/ Expire \/ BeginShutdown
        \/ ShutdownWake \/ TakeSnapshot \/ CancelCaptured \/ FinishSweep \/ WorkerExits

(* Fair scheduling of dispatch and shutdown. Only an open pool needs the
   clock for progress. Worker exit, returns, notifications and user job
   completion are optional. No fairness assumption releases a held slot. *)
Spec == Init /\ [][Next]_vars /\ WF_vars(Dispatch) /\ WF_vars(Expire /\ stop = "open")
        /\ WF_vars(ShutdownWake) /\ WF_vars(TakeSnapshot)
        /\ WF_vars(CancelCaptured) /\ WF_vars(FinishSweep)

TypeOK ==
    /\ workers \in [Slots -> {"vacant", "idle", "held", "returning", "busy", "dead"}]
    /\ pc \in Pending \cup Outstanding \cup {"selected", "done"}
    /\ future \in {"pending", "cancelled", "finished"}
    /\ {selected, registered, publicPid, snapshot, killTarget} \subseteq Slots \cup {None}
    /\ timer \in {"off", "armed", "expired"}
    /\ stop \in {"open", "closingGracefully", "graceful", "closingHard",
                 "hard", "snapshotTaken", "cancelAttempted", "swept"}

NoClaimAfterCutoff == [][(Claim /\ pc' = "claimed") => ~HardCutoff]_vars
OnlyHardCancels == future = "cancelled" => HardCutoff
VisibleAtSnapshot == (stop = "snapshotTaken" /\ pc \in Outstanding) => snapshot = selected
SweepTargetsSnapshot == stop = "swept" => killTarget = snapshot
SendAfterSweepWasTargeted == [][(Send /\ stop = "swept") => killTarget = selected]_vars

(* Check the future on the transition out of the snapshot phase, even when
   dispatch has not advanced since Claim or the sweep skips cancellation. *)
CapturedFutureCancelled ==
    [][(stop = "snapshotTaken" /\ stop' # stop /\ snapshot # None /\ future = "pending")
       => future' = "cancelled"]_vars
FutureStaysSettled == [][future # "pending" => future' = future]_vars

RespectsReuseGrace ==
    [][(Checkout /\ pc' = "selected" /\ selected' \in Vacant /\ stop = "open")
       => (Idle = {} /\ (~Returning \/ timer = "expired"))]_vars

(* Spare capacity or an idle worker suffices for checkout even when the first
   return never finishes. At full capacity only hard shutdown must unblock it. *)
CheckoutProgress == (pc \in Pending /\ (Vacant # {} \/ Idle # {})) ~> (pc \notin Pending)
HardStopSettles == HardCutoff ~> (future # "pending" /\ stop = "swept")
GracefulDrain == (stop = "graceful" /\ (Vacant # {} \/ Idle # {} \/ pc \notin Pending))
                 ~> (pc \in {"sent", "published", "running", "releasing", "done"})
=============================================================================
