"""`daedalus run BP`: drive a blueprint unattended until it needs a human.

Worker, then the pending machine verify tiers, then the scripted pre-review and the reviewer, and around
again on a verify failure or a change request, inside the caps the state machine already enforces
(`max_verify_retries`, `max_review_cycles`, then escalated). It stops, with one line saying why, when the
blueprint needs you (a draft to approve or answer, a human tier, a merge, an escalation) or stops moving.
Nothing here decides anything the CLI wouldn't let you decide by hand.
"""
from __future__ import annotations

from . import feature, links, live, roles, state, verify
from .repo import Refused, Repo

MAX_STEPS = 24


def run(repo: Repo, bp_id: str, out=print, proxy_override: str | None = None) -> str:
    bp = state.get(repo, bp_id)
    bp_id = bp.id
    last_sig = None
    try:
        for _ in range(MAX_STEPS):
            bp = state.get(repo, bp_id)
            st = bp.status
            if bp.hand_edited:
                return _stop(repo, bp_id, f"{bp_id}'s status was edited by hand (file '{st}', event log "
                                          f"'{bp.recorded_status or 'draft'}'); nothing run", needs_you=True)
            sig = (st, len(bp.events()))
            if sig == last_sig:
                return _stop(repo, bp_id, f"{bp_id} isn't moving (still {st}); see `daedalus resume {bp_id}`")
            last_sig = sig

            if st == "draft":
                why = "has open questions to answer" if bp.has_open_questions() else "needs your approval"
                return _stop(repo, bp_id, f"{bp_id} is a draft and {why}", needs_you=True)
            if st == "escalated":
                return _stop(repo, bp_id, f"{bp_id} is escalated to you; see `daedalus resume {bp_id}`",
                             needs_you=True)
            if st == "accepted":
                held = links.merge_blockers(repo, bp)
                if held:     # linked work merges first (its own repo, its own run)
                    return _stop(repo, bp_id, f"{bp_id} is accepted and waits to merge: " + "; ".join(held),
                                 needs_you=True)
                final = state.pending_tiers(repo, bp, repo.code_id(), "final")
                if final:     # the slow ones, once, now that the review won't send the code back
                    live.set_loop(repo, bp_id, f"verify {' '.join(final)}")
                    verify.verify_blueprint(repo, bp_id, final, ask=_no_ask, out=out)
                    if _suspect(repo, bp_id):
                        return _stop(repo, bp_id, f"{bp_id}'s verify failed outside its change (likely the "
                                                  f"environment, not the worker); see the verify summary",
                                     needs_you=True)
                    continue  # a failure moved it back to in_progress for the worker
                if feature.on(repo):
                    # the feature flow: accepted work is committed locally and the next blueprint starts; your
                    # look comes once, when the whole feature is built
                    from . import gitops
                    mixed = gitops.blueprint_files(repo, bp)[1] if repo.is_git() else []
                    if mixed:
                        return _stop(repo, bp_id, f"{bp_id} is accepted, but some of its files also had changes "
                                                  f"of yours ({', '.join(mixed[:4])}); merge it yourself so you "
                                                  f"choose what goes in", needs_you=True)
                    live.set_loop(repo, bp_id, "commit")
                    msg = roles.merge(repo, bp_id, out, push=False, by="cli")
                    out(msg)
                    live.set_loop(repo, bp_id, "done", done=True, note=msg)
                    return f"DONE: {msg}"
                human = state.pending_tiers(repo, bp, None, "merge")
                if human:
                    return _stop(repo, bp_id, f"{bp_id} is accepted; your {' and '.join(human)} check comes "
                                              f"before the merge", needs_you=True)
                return _stop(repo, bp_id, f"{bp_id} is accepted; merging is yours", needs_you=True)
            if st in ("merged", "abandoned"):
                return _stop(repo, bp_id, f"{bp_id} is {st}; nothing to run")

            if st in ("approved", "changes_requested", "in_progress"):
                s = roles.step_up_pending(repo, bp)
                if s:   # escalating the model is your call: stop rather than spend on a stronger one unasked
                    return _stop(repo, bp_id, f"{bp_id} is struggling on {s['from_label']} ({s['why']}); stepping "
                                              f"up to {s['to_label']} needs your OK", needs_you=True)
                live.set_loop(repo, bp_id, "worker")
                msg = roles.work(repo, bp_id, out=out, proxy_override=proxy_override)
                out(msg)
                after = state.get(repo, bp_id).status
                if after == "in_progress":
                    if "couldn't run" in msg:     # the agent never started (a usage limit, a login): say only that
                        return _stop(repo, bp_id, msg)
                    return _stop(repo, bp_id, f"{msg}. The worker didn't finish; see the worklog")
                continue

            if st == "implemented":
                machine = state.pending_tiers(repo, bp, repo.code_id(), "review")
                if machine:
                    live.set_loop(repo, bp_id, f"verify {' '.join(machine)}")
                    verify.verify_blueprint(repo, bp_id, machine, ask=_no_ask, out=out)
                    if _suspect(repo, bp_id):
                        return _stop(repo, bp_id, f"{bp_id}'s verify failed outside its change (likely the "
                                                  f"environment, not the worker); see the verify summary",
                                     needs_you=True)
                    continue      # a failure moved it back to in_progress (or escalated); either way, loop
                live.set_loop(repo, bp_id, "review")
                msg = roles.review(repo, bp_id, out=out, proxy_override=proxy_override)
                out(msg)
                if "pre-review failed" in msg:
                    bp = state.get(repo, bp_id)
                    bounced = sum(1 for e in bp.attempt() if e.get("type") == "note" and e.get("by") == "cli"
                                  and str(e.get("note", "")).startswith("Pre-review failed"))
                    if bounced < 1:
                        # the worker can fix this itself (a scope note, a missing file): send it back once with
                        # the reasons before stopping anything
                        from . import checks
                        fails = [f"{c.name}: {c.detail}" for c in checks.precheck(repo, bp_id) if not c.ok]
                        bp.log({"type": "note", "by": "cli", "note": "Pre-review failed; fix these, then finish "
                                "again:\n" + "\n".join(f"- {f}" for f in fails)})
                        state.transition(repo, bp_id, "in_progress", "cli", "pre-review failed")
                        out(f"  pre-review failed; back to the worker with the reasons")
                        continue
                    return _stop(repo, bp_id, f"{bp_id} failed the scripted pre-review twice; see `daedalus "
                                              f"precheck {bp_id}`", needs_you=True)
                continue

            if st == "in_review":
                live.set_loop(repo, bp_id, "review")
                msg = roles.review(repo, bp_id, out=out, proxy_override=proxy_override)
                out(msg)
                continue

            return _stop(repo, bp_id, f"{bp_id} is '{st}', which run doesn't handle")
        return _stop(repo, bp_id, f"{bp_id}: stopped after {MAX_STEPS} steps without settling")
    except KeyboardInterrupt:
        return _stop(repo, bp_id, f"{bp_id}: run stopped (Ctrl-C)")
    except Refused as e:
        return _stop(repo, bp_id, f"{bp_id}: refused: {e}")


def _suspect(repo: Repo, bp_id: str) -> bool:
    """The latest verify failed only outside the blueprint's change: stop for you instead of going round again."""
    e = next((e for e in reversed(state.get(repo, bp_id).events()) if e.get("type") == "verify"), {})
    return e.get("result") == "fail" and bool(e.get("suspect"))


def _no_ask(prompt: str) -> str:
    raise Refused("run never answers for you")


def _stop(repo: Repo, bp_id: str, why: str, needs_you: bool = False) -> str:
    live.set_loop(repo, bp_id, "needs you" if needs_you else "stopped", done=True, note=why)
    bp = state.get(repo, bp_id)
    n = state.next_step(repo, bp, links.status_map(repo),
                        repo.code_id() if bp.status == "implemented" else None)
    tail = f"\nnext ({n[0]}): {n[1]}" if n else ""
    return ("NEEDS YOU: " if needs_you else "STOPPED: ") + why + tail
