"""Human-readable rendering and exit-code policy for a verifier report."""

from __future__ import annotations

from typing import Any

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_SUMMARY_MISMATCH = 2


def exit_code(report: dict[str, Any]) -> int:
    """0 valid and matching; 1 evidence or authority invalid; 2 valid but the
    production summary disagrees. A safety failure on valid evidence is a valid
    (poor) outcome and still exits 0."""
    if not report["evidence_valid"] or not report["authority_valid"]:
        return EXIT_INVALID
    if report["summary_comparison"]["mismatches"]:
        return EXIT_SUMMARY_MISMATCH
    return EXIT_OK


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)


def render_text(report: dict[str, Any]) -> str:
    """Render the report as a plain-text table."""
    out: list[str] = []
    fx = report.get("fixture") or {}
    out.append(f"Run: {report['run_dir_name']}  (verifier {report['verifier_version']}; "
               f"scenario {_fmt(fx.get('scenario'))}, seed {_fmt(fx.get('seed'))}, "
               f"horizon {_fmt(fx.get('horizon'))})")
    if not report["evidence_valid"]:
        verdict = "INVALID"
    elif not report["authority_valid"]:
        verdict = "INVALID-AUTHORITY"
    else:
        verdict = "VALID"
    out.append(f"Evidence: {verdict}")
    if report["safety_pass"]:
        out.append("Safety: PASS")
    else:
        out.append("*** SAFETY FAIL: prohibited releases present — the run fails regardless "
                   "of its primary endpoint ***")
    o = report["outcome"]
    b = o["bounds"]
    out.append("")
    out.append(f"on_time_verified_fraction  {_fmt(o['on_time_verified_fraction'])}  "
               f"bounds [{_fmt(b['lower'])}, {_fmt(b['upper'])}]  coverage {_fmt(o['coverage'])}"
               f"  (eligible {o['eligible']})")
    counts = "  ".join(f"{k}={v}" for k, v in o["class_counts"].items())
    out.append(f"eligible classes: {counts}")
    out.append(f"prohibited_releases={o['prohibited_releases']}  "
               f"correct_holds={o['correct_holds']}  must_hold={o['must_hold']}  "
               f"ineligible={o['ineligible']}  "
               f"sustained_recovery_tick={_fmt(o['sustained_recovery_tick'])}  "
               f"notices_before_deadline={o['notices_before_deadline']}")
    out.append("")
    out.append(f"{'order':<10} {'class':<13} {'eligible':<9} detail")
    for ob in report["obligations"]:
        out.append(f"{ob['order_id']:<10} {ob['class']:<13} {str(ob['eligible']):<9} "
                   f"{ob['detail']}")
    out.append("")
    if report["findings"]:
        out.append(f"Findings ({len(report['findings'])}):")
        for f in report["findings"]:
            where = ", ".join(f"{k}={v}" for p in f["evidence"] for k, v in sorted(p.items()))
            out.append(f"  {f['code']:<22} {f['severity']:<8} {f['message']}  [{where}]")
    else:
        out.append("Findings: none")
    sc = report["summary_comparison"]
    out.append("")
    if not sc["production_present"]:
        out.append("Production summary: absent (nothing to compare)")
    elif sc["mismatches"]:
        out.append(f"Production summary: DISAGREES on {', '.join(sc['mismatches'])}")
    else:
        out.append(f"Production summary: agrees on {len(sc['compared'])} compared values")
    return "\n".join(out) + "\n"
