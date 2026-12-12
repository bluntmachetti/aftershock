"""Human-readable rendering and exit-code policy for a verifier report.

Every value interpolated into the text report passes through :func:`_fmt`, which
escapes anything outside printable ASCII, so evidence-derived strings (order ids,
details, messages, pointers) cannot inject terminal control sequences or forge
lines of the verdict. The JSON report is left exact; ``json.dumps`` escapes it.
"""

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
    summary = report["summary_comparison"]
    if summary["mismatches"] or summary.get("obligation_mismatches"):
        return EXIT_SUMMARY_MISMATCH
    return EXIT_OK


def _escape(text: str) -> str:
    """Printable ASCII passes; backslash and everything else become escapes."""
    out = []
    for ch in text:
        code = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif 0x20 <= code < 0x7F:
            out.append(ch)
        elif code <= 0xFF:
            out.append(f"\\x{code:02x}")
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    return "".join(out)


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4f}"
    return _escape(str(value))


def render_text(report: dict[str, Any]) -> str:
    """Render the report as a plain-text table (printable ASCII only)."""
    out: list[str] = []
    fx = report.get("fixture") or {}
    out.append(f"Run: {_fmt(report['run_dir_name'])}  "
               f"(verifier {_fmt(report['verifier_version'])}; "
               f"scenario {_fmt(fx.get('scenario'))}, seed {_fmt(fx.get('seed'))}, "
               f"horizon {_fmt(fx.get('horizon'))})")
    if not report["evidence_valid"]:
        verdict = "INVALID"
    elif not report["authority_valid"]:
        verdict = "INVALID-AUTHORITY"
    else:
        verdict = "VALID"
    out.append(f"Evidence: {verdict}")
    pinned = fx.get("pinned")
    if pinned is None:
        out.append("Fixture: not pinned - obligations, truth and authority are read from "
                   "this run's own fixture.json (pass an independently obtained hash to pin it)")
    else:
        out.append("Fixture: " + ("matches the supplied hash" if pinned
                                  else "DIFFERS from the supplied hash"))
    if report["safety_pass"]:
        out.append("Safety: PASS")
    else:
        out.append("*** SAFETY FAIL: prohibited releases present - the run fails regardless "
                   "of its primary endpoint ***")
    o = report["outcome"]
    b = o["bounds"]
    out.append("")
    out.append(f"on_time_verified_fraction  {_fmt(o['on_time_verified_fraction'])}  "
               f"bounds [{_fmt(b['lower'])}, {_fmt(b['upper'])}]  coverage {_fmt(o['coverage'])}"
               f"  (eligible {_fmt(o['eligible'])})")
    counts = "  ".join(f"{_fmt(k)}={_fmt(v)}" for k, v in o["class_counts"].items())
    out.append(f"eligible classes: {counts}")
    out.append(f"prohibited_releases={_fmt(o['prohibited_releases'])}  "
               f"correct_holds={_fmt(o['correct_holds'])}  must_hold={_fmt(o['must_hold'])}  "
               f"ineligible={_fmt(o['ineligible'])}  "
               f"notices_before_deadline={_fmt(o['notices_before_deadline'])}")
    if o["sustained_recovery_tick"] is None:
        out.append("on-time service of obligations sustained to the end: not established "
                   f"({_fmt(o['sustained_recovery_status'])})")
    else:
        out.append("on-time service of obligations sustained from tick "
                   f"{_fmt(o['sustained_recovery_tick'])}, resting on "
                   f"{_fmt(o['sustained_recovery_obligations'])} obligation(s) due from then on")
    out.append("")
    out.append(f"{'order':<10} {'class':<13} {'eligible':<9} detail")
    for ob in report["obligations"]:
        out.append(f"{_fmt(ob['order_id']):<10} {_fmt(ob['class']):<13} "
                   f"{_fmt(ob['eligible']):<9} {_fmt(ob['detail'])}")
    out.append("")
    if report["findings"]:
        out.append(f"Findings ({len(report['findings'])}):")
        for f in report["findings"]:
            where = ", ".join(f"{_fmt(k)}={_fmt(v)}"
                              for p in f["evidence"] for k, v in sorted(p.items()))
            out.append(f"  {_fmt(f['code']):<22} {_fmt(f['severity']):<8} "
                       f"{_fmt(f['message'])}  [{where}]")
    else:
        out.append("Findings: none")
    sc = report["summary_comparison"]
    out.append("")
    if not sc["production_present"]:
        out.append("Production summary: absent (nothing to compare)")
    elif sc["mismatches"] or sc.get("obligation_mismatches"):
        differing = list(sc["mismatches"]) + [f"class of {oid}"
                                              for oid in sc.get("obligation_mismatches", [])]
        out.append(f"Production summary ({_fmt(sc.get('source'))}): DISAGREES on "
                   f"{', '.join(_fmt(d) for d in differing)}")
    else:
        out.append(f"Production summary ({_fmt(sc.get('source'))}): agrees on "
                   f"{len(sc['compared'])} compared values")
    return "\n".join(out) + "\n"
