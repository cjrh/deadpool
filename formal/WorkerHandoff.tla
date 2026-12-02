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
Terminal == {"done", "cancelled"}

VARIABLES workers, pc, selected, registered, publicPid, timer, stop, snapshot
vars == <<workers, pc, selected, registered, publicPid, timer, stop, snapshot>>

Init ==
    /\ workers \in [Slots -> {"vacant", "held", "returning"}]
    /\ workers["warm"] = "returning"
    /\ workers["spare"] \in {"vacant", "held"}
    /\ pc = "checkout"
    /\ selected = None /\ registered = None /\ publicPid = None
    /\ timer = "off" /\ stop = "open" /\ snapshot = None

HardCutoff == stop \in {"closingHard", "hard", "snapshotTaken", "swept"}
Idle == {w \in Slots : workers[w] = "idle"}
Vacant == {w \in Slots : workers[w] = "vacant"}
Returning == workers["warm"] = "returning"

(* get_process under _checkout_lock. With one dispatcher, a returning worker
   is unclaimed. Selecting a slot means checking out or starting a worker. *)
Checkout ==
    /\ pc = "checkout"
    /\ IF Fixed /\ HardCutoff THEN
           /\ pc' = "cancelled"
           /\ UNCHANGED <<workers, selected, timer>>
       ELSE LET mayGrow == ~Returning \/ (Fixed /\ (timer = "expired" \/ stop # "open"))
                eligible == IF Idle # {} THEN Idle ELSE IF mayGrow THEN Vacant ELSE {}
            IN IF eligible # {} THEN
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
    /\ UNCHANGED <<registered, publicPid, stop, snapshot>>

Wake == IF pc = "waiting" THEN "checkout" ELSE pc

(* A successful return supplies an idle worker. A failed return still wakes
   checkout to reconsider capacity. Neither outcome is assumed to occur. *)
FinishReturn ==
    /\ Returning
    /\ \E outcome \in {"idle", "vacant"} :
           workers' = [workers EXCEPT !["warm"] = outcome]
    /\ pc' = Wake
    /\ UNCHANGED <<selected, registered, publicPid, timer, stop, snapshot>>

(* Notifications can occur before the absolute deadline. Waking and checking
   again leaves an armed timer armed. No wall-clock duration is modeled. *)
Notify ==
    /\ pc = "waiting"
    /\ pc' = "checkout"
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, stop, snapshot>>

Expire ==
    /\ pc \in Pending /\ timer = "armed"
    /\ timer' = "expired" /\ pc' = Wake
    /\ UNCHANGED <<workers, selected, registered, publicPid, stop, snapshot>>

(* run_task after get_process returns. In the fix this decision and recording
   the actual process identity share _workers_lock with the shutdown cutoff. *)
Claim ==
    /\ pc = "selected"
    /\ IF Fixed /\ HardCutoff THEN
           /\ pc' = "cancelled"
           /\ workers' = [workers EXCEPT ![selected] = "idle"]
           /\ UNCHANGED registered
       ELSE
           /\ pc' = "claimed"
           /\ registered' = IF Fixed THEN selected ELSE None
           /\ UNCHANGED workers
    /\ UNCHANGED <<selected, publicPid, timer, stop, snapshot>>

(* A successful first pipe write can start user code. The only interlock
   here is whether the process lives. Sending does not consult the cutoff. *)
Send ==
    /\ pc = "claimed" /\ workers[selected] = "busy"
    /\ pc' = "sent"
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, stop, snapshot>>

PublishPid ==
    /\ pc = "sent"
    /\ publicPid' = selected /\ pc' = "published"
    /\ UNCHANGED <<workers, selected, registered, timer, stop, snapshot>>

ObserveJob ==
    /\ pc = "published"
    /\ registered' = IF Fixed THEN registered ELSE publicPid
    /\ pc' = "running"
    /\ UNCHANGED <<workers, selected, publicPid, timer, stop, snapshot>>

Complete ==
    /\ pc = "running" /\ workers[selected] = "busy"
    /\ pc' = "done" /\ registered' = None
    /\ workers' = [workers EXCEPT ![selected] = "idle"]
    /\ UNCHANGED <<selected, publicPid, timer, stop, snapshot>>

(* The three non-hard modes have the same behavior for this dequeued job.
   Notification, cancellation snapshot, and processing it are distinct. *)
BeginShutdown ==
    /\ AllowShutdown /\ stop = "open"
    /\ stop' \in {"closingGracefully", "closingHard"}
    /\ UNCHANGED <<workers, pc, selected, registered, publicPid, timer, snapshot>>

ShutdownWake ==
    /\ stop \in {"closingGracefully", "closingHard"}
    /\ stop' = IF stop = "closingHard" THEN "hard" ELSE "graceful"
    /\ pc' = IF Fixed THEN Wake ELSE pc
    /\ UNCHANGED <<workers, selected, registered, publicPid, timer, snapshot>>

TakeSnapshot ==
    /\ stop = "hard"
    /\ snapshot' = registered /\ stop' = "snapshotTaken"
    /\ UNCHANGED <<workers, pc, selected, registered, publicPid, timer>>

FinishSweep ==
    /\ stop = "snapshotTaken"
    /\ stop' = "swept"
    /\ workers' = IF snapshot = None THEN workers
                  ELSE [workers EXCEPT ![snapshot] = "dead"]
    /\ UNCHANGED <<pc, selected, registered, publicPid, timer, snapshot>>

(* Cancelling a future does not unschedule its dispatch thread. That thread can
   still attempt a write. A dead worker cannot accept it, and the closed gate
   cancels a broken-pipe retry. Collapse this cleanup into one action. *)
DetectDeath ==
    /\ pc \in {"claimed", "sent", "published", "running"}
    /\ workers[selected] = "dead"
    /\ pc' = "cancelled" /\ registered' = None
    /\ UNCHANGED <<workers, selected, publicPid, timer, stop, snapshot>>

Dispatch == Checkout \/ Claim \/ Send \/ PublishPid \/ ObserveJob \/ DetectDeath
Next == Dispatch \/ Complete \/ FinishReturn \/ Notify \/ Expire \/ BeginShutdown
        \/ ShutdownWake \/ TakeSnapshot \/ FinishSweep

(* Fair scheduling of dispatch and shutdown. Only an open pool needs the
   clock for progress. Returns, notifications and user job completion are
   optional. No fairness assumption releases a held slot. *)
Spec == Init /\ [][Next]_vars /\ WF_vars(Dispatch) /\ WF_vars(Expire /\ stop = "open")
        /\ WF_vars(ShutdownWake) /\ WF_vars(TakeSnapshot) /\ WF_vars(FinishSweep)

TypeOK ==
    /\ workers \in [Slots -> {"vacant", "idle", "held", "returning", "busy", "dead"}]
    /\ pc \in Pending \cup Terminal \cup {"selected", "claimed", "sent", "published", "running"}
    /\ {selected, registered, publicPid, snapshot} \subseteq Slots \cup {None}
    /\ timer \in {"off", "armed", "expired"}
    /\ stop \in {"open", "closingGracefully", "graceful", "closingHard",
                 "hard", "snapshotTaken", "swept"}

(* Inspect actions so a transient send or late claim cannot be hidden by
   subsequent cancellation. Pre-cutoff claims can send until their kill. *)
NoSendAfterSweep == [][Send => stop # "swept"]_vars
NoClaimAfterCutoff == [][(Claim /\ pc' = "claimed") => ~HardCutoff]_vars
OnlyHardCancels == pc = "cancelled" => HardCutoff
VisibleAtSnapshot ==
    (stop = "snapshotTaken" /\ pc \in {"claimed", "sent", "published", "running"})
    => snapshot = selected

(* Spare capacity or an idle worker suffices for checkout even when the first
   return never finishes. At full capacity only hard shutdown must unblock it. *)
CheckoutProgress == (pc \in Pending /\ (Vacant # {} \/ Idle # {})) ~> (pc \notin Pending)
HardStopSettles == HardCutoff ~> (pc \in Terminal)
GracefulDrain == (stop = "graceful" /\ (Vacant # {} \/ Idle # {} \/ pc \notin Pending))
                 ~> (pc \in {"sent", "published", "running", "done"})
=============================================================================
