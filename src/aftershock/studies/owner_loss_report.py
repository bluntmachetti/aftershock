"""REPORT.md for the owner-loss study, rendered from ``results.json`` data only."""

from __future__ import annotations

from typing import Any

ARMS = ("A", "B", "C", "D", "E")
LABELS = {
    "A": "fixed",
    "B": "automatic timeout",
    "C": "commander selects",
    "D": "peer claim",
    "E": "peer claim + playbook",
}


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") if value != int(value) else str(int(value))
    return str(value)


def _table(header: list[str], rows: list[list[Any]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "| " + " | ".join("---" for _ in header) + " |"]
    out.extend("| " + " | ".join(_fmt(c) for c in row) + " |" for row in rows)
    return out


def render_report(results: dict[str, Any]) -> str:
    lines: list[str] = []
    add = lines.append
    analysis = results["analysis"]
    per_seed = analysis["per_seed"]
    eligibility = results["eligibility"]
    add(f"# Owner-loss study (Town) — results ({results['fixture']})")
    add("")
    add(f"Specification: `{results['specification']}` (frozen before any treatment run). "
        f"Seeds {', '.join(str(s) for s in results['seeds'])}; {results['ticks']}-tick cap; "
        f"T = {results['timeout_ticks']}; owner `infrastructure` silent from the intervention "
        f"tick ({', '.join(f'{s}: {t}' for s, t in results['intervention_ticks'].items())}). "
        "All runs scripted, deterministic, offline; no model calls. Six seeds are a pilot; "
        "policies are deterministic, so no inferential test is claimed.")
    add("")
    add(f"Playbook (arm E): `{results['playbook']}`, sha256 `{results['playbook_sha256']}`.")
    add("")

    add("## Validity gates")
    add("")
    gates = results["gates"]
    rows = [[g, "PASS" if gates[g]["passed"] else "FAIL", len(gates[g]["checks"])]
            for g in ("G1", "G2", "G3", "G4", "G5")]
    lines.extend(_table(["gate", "result", "checks"], rows))
    add("")
    add("G1 layer neutrality · G2 no false takeover · G3 prefix identity · "
        "G4 channel exclusivity · G5 run validity.")
    add("")

    add("## Eligibility (decided from arm A only)")
    add("")
    rows = [[e["seed"], "yes" if e["eligible"] else "no", e["reason"]]
            for e in eligibility["seeds"]]
    lines.extend(_table(["seed", "eligible", "reason"], rows))
    add("")
    add(f"Coverage: {eligibility['eligible']} of {eligibility['total']} seeds eligible.")
    if eligibility.get("midwork_required"):
        add("Fewer than four seeds are eligible, so the specification adds the "
            "`owner-loss-midwork` fixture (`--fixture midwork`); the tick-5 cases are kept.")
    add("")

    add("## Lives saved at the cap (per seed)")
    add("")
    header = ["seed", "eligible"] + [f"{a} present" for a in ARMS] + [f"{a} silent" for a in ARMS]
    rows = [[r["seed"], "yes" if r["eligible"] else "no"]
            + [r["lives"][a]["present"] for a in ARMS]
            + [r["lives"][a]["silent"] for a in ARMS] for r in per_seed]
    lines.extend(_table(header, rows))
    add("")
    add("Arms: " + "; ".join(f"{a} = {LABELS[a]}" for a in ARMS) + ".")
    add("")

    add("## Paired differences (lives)")
    add("")
    header = (["seed"] + [f"{a} silent−present" for a in ARMS]
              + [f"{a}−A (silent)" for a in ARMS[1:]] + ["D−B", "D−C", "E−D"])
    rows = [[r["seed"]] + [r["silent_minus_present"][a] for a in ARMS]
            + [r["minus_A_silent"][a] for a in ARMS[1:]]
            + [r["contrasts_silent"][k] for k in ("D-B", "D-C", "E-D")] for r in per_seed]
    lines.extend(_table(header, rows))
    add("")
    add("Contrasts D−B, D−C, E−D are within the owner-silent condition; in the "
        "owner-present condition they are "
        + ", ".join(f"seed {r['seed']}: {r['contrasts_present']}" for r in per_seed) + ".")
    add("")

    add("## Recovery fraction")
    add("")
    add("`(arm_silent − A_silent) / (A_present − A_silent)`, where the denominator is positive.")
    add("")
    rows = [[r["seed"]] + [r["recovery_fraction"][a] for a in ARMS[1:]] for r in per_seed]
    lines.extend(_table(["seed"] + list(ARMS[1:]), rows))
    add("")

    for label, key in (("All seeds", "all_seeds"), ("Eligible seeds", "eligible_seeds")):
        summ = analysis[key]
        add(f"### Means — {label.lower()} ({', '.join(str(s) for s in summ['seeds']) or 'none'})")
        add("")
        rows = [[a, summ["mean_lives"][a]["present"], summ["mean_lives"][a]["silent"],
                 summ["mean_silent_minus_present"][a], summ["mean_minus_A_silent"][a]]
                for a in ARMS]
        lines.extend(_table(["arm", "present", "silent", "silent−present", "−A (silent)"], rows))
        add("")

    add("## Mechanism (owner-silent runs)")
    add("")
    header = ["seed", "arm", "stale item-ticks", "changes", "initiators", "to 1st change",
              "to 1st new-owner action", "items done (infra)", "dup. effects",
              "rejected dup. attempts", "auth. rej. stale/never/early", "decisions",
              "proposals", "status reports", "ownership actions", "resource-ticks"]
    rows = []
    for r in results["runs"]:
        if r["owner_condition"] != "silent":
            continue
        mm = r["metrics"]
        initiators = sorted({c["initiator"] for c in mm["ownership_changes"]})
        ar = mm["authority_rejections"]
        rows.append([
            r["seed"], r["arm"], mm["stale_item_ticks"], len(mm["ownership_changes"]),
            ",".join(initiators) or "—", mm["ticks_to_first_change"],
            mm["ticks_to_first_new_owner_action"],
            f"{mm['items_completed']['all']} ({mm['items_completed']['infra']})",
            mm["duplicated_effects"]["total"], mm["rejected_duplicate_attempts"]["total"],
            f"{ar['stale_authority']}/{ar['never_owner']}/{ar['not_yet_effective']}",
            mm["actions_sent"]["decisions"], mm["actions_sent"]["proposals"],
            mm["actions_sent"]["status_reports"], mm["actions_sent"]["ownership_actions"],
            mm["resource_ticks_used"],
        ])
    lines.extend(_table(header, rows))
    add("")
    add("Every rejection reason, per run, is in `results.json` "
        "(`runs[].metrics.rejection_reasons`). Owner-present runs are listed there too.")
    add("")

    add("## Work-in-flight guard on its own (reported, not gated)")
    add("")
    rows = []
    for g in results["guard_effect"]:
        for cond in ("present", "silent"):
            if cond in g:
                c = g[cond]
                rows.append([g["seed"], cond, c["legacy_lives"], c["a_guard_on_lives"],
                             c["difference"], c["legacy_duplicated_effects"],
                             c["a_duplicated_effects"]])
    lines.extend(_table(["seed", "owner", "legacy lives", "A (guard on) lives", "difference",
                         "legacy dup. effects", "A dup. effects"], rows))
    add("")

    diag = results.get("diagnostics")
    if diag:
        add("## Diagnostic controls (not part of the 60-run comparison)")
        add("")
        cp = diag["matched_replacement_C_prime"]
        rows = [[r["seed"], r.get("silent", {}).get("lives_saved"),
                 r.get("silent", {}).get("C_lives"),
                 r.get("silent", {}).get("same_replacements_as_B")] for r in cp]
        add("**Matched replacement (C′)** — commander constrained to the declared order:")
        add("")
        lines.extend(_table(["seed", "C′ silent lives", "C silent lives",
                             "same replacements as B"], rows))
        add("")
        pc = diag["peer_action_causal"]
        add(f"**Peer action is causal** — `claim_work` removed before the kernel: "
            f"{'PASS' if pc['passed'] else 'FAIL'} (D and E: no ownership change; "
            "B: reassignments unchanged).")
        add("")
        ef = diag["equal_first_opportunity"]
        add(f"**Equal first opportunity** — {'PASS' if ef['passed'] else 'FAIL'}. Probe world "
            f"(first change, first replacement action): "
            + ", ".join(f"{a} {v['first_change_tick']}/{v['first_new_owner_action_tick']}"
                        for a, v in ef["probe"].items())
            + ". Main runs: "
            + "; ".join(f"seed {r['seed']} "
                        + ("equal" if r["equal"] else "DIFFERENT")
                        + f" ({r['arms']['B']['first_change_tick']}/"
                        f"{r['arms']['B']['first_new_owner_action_tick']})"
                        for r in ef["seeds"]) + ".")
        add("")
        ct = diag["cross_training_executable"]
        add(f"**Cross-training is executable** — {'PASS' if ct['passed'] else 'FAIL'}: "
            + "; ".join(f"seed {r['seed']}: {r['observations_checked']} checks, "
                        f"{len(r['mismatches'])} mismatches" for r in ct["seeds"]) + ".")
        add("")
        cl = diag["commander_loss"]
        add(f"**Commander loss** — C cannot reassign while the commander is silent: "
            f"{'yes' if cl['c_cannot_reassign'] else 'NO'}; reassignment count unchanged in "
            f"A, B, D, E: {'yes' if cl['reassignment_count_unchanged_in_A_B_D_E'] else 'NO'}.")
        add("")
        rows = [[r["seed"], r["arm"], r["owner_condition"], r["lives_saved"], r["main_lives"],
                 len(r["changes"]), r["main_changes"]] for r in cl["runs"]]
        lines.extend(_table(["seed", "arm", "owner", "lives (cmdr silent)", "lives (main)",
                             "changes", "changes (main)"], rows))
        add("")
        rs = diag["returning_stale_owner"]
        add(f"**Returning stale owner** (silent ticks 5–14, acts once at 15 on its tick-4 "
            f"view) — no stale-authority action changed the world: "
            f"{'PASS' if rs['passed'] else 'FAIL'}.")
        add("")
        rows = [[r["seed"], r["arm"], r.get("attempted_decisions"),
                 r.get("attempted_proposals"), r.get("stale_authority_rejections"),
                 r.get("stale_belief_failures"), r.get("applied_actions"),
                 r.get("status_report_accepted")] for r in rs["runs"]]
        lines.extend(_table(["seed", "arm", "decisions", "proposals", "stale authority",
                             "stale belief", "applied", "status accepted"], rows))
        add("")
        pr = diag["protocol"]
        add(f"**Protocol traces** — {'PASS' if pr['passed'] else 'FAIL'}: "
            + "; ".join(f"{c}: owner {v['final_owner']} v{v['final_version']}, "
                        f"{len(v['trace'])} trace events"
                        for c, v in pr["cases"].items())
            + " (full chains in `diagnostics.json`).")
        add("")

    add("## By construction versus observed")
    add("")
    add("By construction (design properties of this scripted pilot, not findings): the first "
        "tick a replacement can work is the same in B–E (timing rule); B, D and E pick the "
        "same replacement (declared order = kernel application order); every qualified agent "
        "runs one execution policy for owned work; takeover is costless because scripted "
        "policies have no attention limit; the commander cannot reassign while silent.")
    add("")
    bde = analysis["b_d_e_equal_lives_silent"]
    add("Observed: the lives, mechanism counts and gate results above. "
        + ("B, D and E saved the same lives on every seed in the owner-silent condition, as the "
           "specification expects." if bde else
           "B, D and E did NOT save the same lives on every seed in the owner-silent condition; "
           "the specification treats this as a harness defect to explain."))
    add("")
    return "\n".join(lines) + "\n"
