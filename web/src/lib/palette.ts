// Single source of truth for JS/SVG colors (hex literals) shared across
// TownMap / BenchTab / RunPicker / LiveTab / AgentInspector / CompareTab.
//
// DOM/Tailwind surfaces use the semantic `eoc.*` / `signal.*` / `text-eoc-*`
// token classes (backed by the RGB-channel vars in index.css). This module is
// for places Tailwind can't reach: SVG `fill`/`stroke`, inline `style`, and
// chart libraries that need raw hex strings. Per the design DoD, ALL #rrggbb
// literals in the web app live here — components import from this file rather
// than redefining their own.

import type { MissionState, ProvenanceLabel } from '../types'

// Derive the literal unions from the canonical MissionState interface (kind and
// status are inline unions there) so this file stays in lock-step with types.ts
// without that file having to export extra aliases.
type MissionKind = MissionState['kind']
type MissionStatus = MissionState['status']

/** Mission-kind marker colors. Values mirror the RGB-channel signal.* tokens
 *  where they overlap (fire=red, collapse_rescue=amber, medical_surge=cyan) and
 *  add a violet for infra_repair. Copied verbatim from the original TownMap map. */
export const MISSION_KIND_COLORS: Record<MissionKind, string> = {
  fire: '#ef4444',
  collapse_rescue: '#f59e0b',
  medical_surge: '#22d3ee',
  infra_repair: '#a78bfa',
}

/** Mission lifecycle status colors (open = active amber, resolved = green,
 *  failed = red). Used for status fills, chips, and legend swatches. */
export const STATUS_COLORS: Record<MissionStatus, string> = {
  open: '#f59e0b',
  resolved: '#4ade80',
  failed: '#ef4444',
}

/** Arm coding — fixed once, used everywhere. `society = cyan`, the comparison
 *  baseline (swarm/solo) `= amber`. Drives compare mode's "good vs baseline"
 *  read; never reassign per-component. */
export const ARM_COLORS = {
  society: '#22d3ee',
  baseline: '#f59e0b',
} as const

/** Fallback for an unknown mission kind / arm (matches text-eoc-secondary). */
export const FALLBACK_COLOR = '#94a3b8'

// ---------------------------------------------------------------------------
// Scenario packs (task #4) — hazard accents + two-tier provenance badges.
// ---------------------------------------------------------------------------

/** Hazard accent map (delta 7): a REAL/dispatch hazard gets a signal accent so
 *  the hazard chip reads as ground-truth; the synthetic placeholder is a DIM,
 *  neutral token (matches text-eoc-faint, never a signal color). The chip is the
 *  one place a scenario surface carries a signal accent — provenance badges stay
 *  neutral (see PROVENANCE_COLORS).
 *
 *  Real hazard labels come from the pack's free `hazard` field
 *  (earthquake|hurricane_flood|storm|routine|...); `synthetic` is the sentinel
 *  the UI uses for a run with no scenario (SYN·QUAKE). Unknown real hazards fall
 *  back to HAZARD_REAL_ACCENT via `hazardAccent`. */
export const HAZARD_COLORS = {
  /** Signal accent shared by every REAL hazard chip (steel-cyan-leaning green is
   *  intentionally NOT used; we reuse the established green signal so "real data"
   *  reads as a confirmed/verified accent, distinct from amber baseline and cyan
   *  society arm colors). */
  earthquake: '#4ade80',
  hurricane_flood: '#4ade80',
  storm: '#4ade80',
  routine: '#4ade80',
  /** The synthetic sentinel — dim/neutral, no signal. Matches --text-eoc-faint. */
  synthetic: '#475569',
} as const

/** Accent for any REAL hazard chip (the signal-green "verified data" accent). */
export const HAZARD_REAL_ACCENT = '#4ade80'

/** Dim/neutral accent for the synthetic (no-scenario) hazard chip. */
export const HAZARD_SYNTHETIC_ACCENT = '#475569'

/** Resolve a hazard label to its chip accent. A null/absent hazard (synthetic
 *  run) returns the dim token; a known hazard returns its mapped accent; an
 *  unknown-but-present (real) hazard returns the shared real accent — never the
 *  synthetic dim, so a new real pack still reads as ground truth. */
export function hazardAccent(hazard: string | null | undefined): string {
  if (!hazard || hazard === 'synthetic') return HAZARD_SYNTHETIC_ACCENT
  return (
    (HAZARD_COLORS as Record<string, string>)[hazard] ?? HAZARD_REAL_ACCENT
  )
}

/** Two-tier provenance badge styling (delta 5). NEUTRAL colors only — these must
 *  NOT reuse ARM_COLORS.society (#22d3ee cyan) or ARM_COLORS.baseline (#f59e0b
 *  amber), because RealityStrip pairs grey-real vs arm-color-agent and any reuse
 *  would collide on that very strip.
 *
 *  Tier 1 (REAL): solid fill — ground truth, the strongest neutral.
 *  Tier 2 (MAPPED/INFERRED/SYNTHETIC): ghost/dotted border, no fill — so
 *  `INFERRED` never reads as an error. `border` is the stroke/outline color,
 *  `fill` the (transparent for ghosts) background, `text` the label color. */
export const PROVENANCE_COLORS: Record<
  ProvenanceLabel,
  { border: string; fill: string; text: string }
> = {
  // Solid neutral fill — bright text on the raised neutral chip.
  real: { border: '#94a3b8', fill: '#94a3b8', text: '#0a0e1a' },
  // Ghost/dotted borders, transparent fill, neutral text. Distinct dimness per
  // tier (mapped slightly brighter than inferred/synthetic) but all neutral.
  mapped: { border: '#94a3b8', fill: 'transparent', text: '#94a3b8' },
  inferred: { border: '#475569', fill: 'transparent', text: '#94a3b8' },
  synthetic: { border: '#475569', fill: 'transparent', text: '#475569' },
} as const

/** Whether a provenance tier is the solid-fill REAL tier (vs a ghost border). */
export function isRealProvenance(label: ProvenanceLabel): boolean {
  return label === 'real'
}

// ---------------------------------------------------------------------------
// Mission Control map (Map-tab redesign) — ADDITIVE tokens only. Everything
// above (MISSION_KIND/STATUS/ARM/PROVENANCE + hazard) is frozen byte-for-byte,
// so every other tab and the arm-color/provenance contracts stay identical.
// ---------------------------------------------------------------------------

/** Contention-overlay accent — the prototype's `--caution` yellow. Deliberately
 *  NOT baseline amber (#f59e0b): a contested link must never read as "the
 *  baseline arm". Drives the dashed RPR link, arrowhead, label, and pin halo.
 *  The one genuinely-new hex in this file. */
export const CONTENTION_COLOR = '#ffd24a'

/** Condition-state (EOC header) colors. Mapped onto the EXISTING signals — no
 *  new hues: red=critical, amber=urgent/open, blue=society/info, green=nominal. */
export const CONDITION_COLORS = {
  red: STATUS_COLORS.failed, // #ef4444
  amber: STATUS_COLORS.open, // #f59e0b
  blue: ARM_COLORS.society, // #22d3ee
  green: STATUS_COLORS.resolved, // #4ade80
} as const

/** EOC condition levels, brightest (most urgent) first. */
export type ConditionLevel = keyof typeof CONDITION_COLORS

// ---------------------------------------------------------------------------
// Bench verdict (Day 2) — ADDITIVE token only, above the freeze line.
// ---------------------------------------------------------------------------

/** Paired-comparison verdict accent (bench.paired_comparisons verdict).
 *  Mapped onto EXISTING semantic signals — no new hues: credible = green
 *  (resolved), suggestive = amber (open), noise = neutral grey (fallback).
 *  Drives the BenchTab verdict badge + CI/p accents so a non-significant
 *  effect never reads as a win. */
export const VERDICT_COLORS = {
  credible: STATUS_COLORS.resolved, // #4ade80
  suggestive: STATUS_COLORS.open, // #f59e0b
  noise: FALLBACK_COLOR, // #94a3b8
} as const

// ---------------------------------------------------------------------------
// Counterfactual (intervention replay)
// ---------------------------------------------------------------------------

/** Accent for the divergence marker on the scrubber — a magenta-pink that
 *  is deliberately distinct from both cyan (society) and amber (baseline),
 *  so "DIVERGES HERE" reads as a unique intervention callout. */
export const COUNTERFACTUAL_ACCENT = '#e879f9'

// ---------------------------------------------------------------------------
// Recovery view (domain-aware replay) — ADDITIVE tokens, mapped onto the
// existing signals. Every class / mechanism also carries a text label in the
// UI, so colour is never the only carrier of meaning.
// ---------------------------------------------------------------------------

/** Verified obligation class accents: met = green, a soft miss (late / backlog /
 *  held / unassessed) = amber, a safety or correctness failure = red, and the
 *  non-counting classes (correct hold, ineligible) = neutral grey. */
export const OBLIGATION_CLASS_COLORS: Record<string, string> = {
  success: STATUS_COLORS.resolved,
  correct_hold: STATUS_COLORS.resolved,
  late: STATUS_COLORS.open,
  backlog: STATUS_COLORS.open,
  held: STATUS_COLORS.open,
  unassessed: STATUS_COLORS.open,
  prohibited: STATUS_COLORS.failed,
  duplicate: STATUS_COLORS.failed,
  incorrect: STATUS_COLORS.failed,
  ineligible: FALLBACK_COLOR,
}

/** Ownership-change mechanism accents. The default assignment is neutral; a
 *  takeover by a peer uses the counterfactual magenta so it never reads as an
 *  arm colour; commander assignment and handoff reuse the green signal; a
 *  timeout reuses the contention yellow. */
export const MECHANISM_COLORS: Record<string, string> = {
  default: FALLBACK_COLOR,
  timeout: CONTENTION_COLOR,
  commander_assign: STATUS_COLORS.resolved,
  peer_claim: COUNTERFACTUAL_ACCENT,
  handoff: STATUS_COLORS.resolved,
}

/** Recovery scrubber marker accents. */
export const RECOVERY_MARKER_COLORS = {
  ownership: COUNTERFACTUAL_ACCENT,
  silence: FALLBACK_COLOR,
  rejection: STATUS_COLORS.open,
  safety: STATUS_COLORS.failed,
} as const

/** Owner-lane segment fill (neutral, so the text label carries identity). */
export const OWNER_LANE_COLOR = HAZARD_SYNTHETIC_ACCENT

/** The SAFETY FAIL banner accent. */
export const SAFETY_FAIL_COLOR = STATUS_COLORS.failed

/** Incident board tones (GET /api/runs/{id}/board). The board document speaks
 *  only these five tones; every node and badge also carries a text label. `info`
 *  reuses the violet accent rather than cyan so it never reads as an arm colour. */
export const BOARD_TONE_COLORS = {
  ok: STATUS_COLORS.resolved,
  warn: STATUS_COLORS.open,
  bad: STATUS_COLORS.failed,
  neutral: FALLBACK_COLOR,
  info: MISSION_KIND_COLORS.infra_repair,
} as const

/** Outline for a board node whose state or badges changed since the previous
 *  recorded tick (reuses the contention yellow). */
export const BOARD_CHANGED_COLOR = CONTENTION_COLOR

// ---------------------------------------------------------------------------
// Order recovery console — a light working surface of its own (ADDITIVE). Blue
// is on time / working, amber is late, crimson is unsafe or silent; every state
// also carries a word or a distinct mark shape.
// ---------------------------------------------------------------------------
export const ORDER_COLORS = {
  ink: '#10233A',
  muted: '#4A5B6D',
  page: '#E9EEF2',
  panel: '#FFFFFF',
  tint: '#E3EAF1',
  off: '#DDE4EA',
  shut: '#EEF2F5',
  hair: '#CBD5DE',
  edge: '#B9C5D0',
  line: '#8595A5',
  empty: '#D5DEE6',
  action: '#1F5A99',
  good: '#2868AD',
  late: '#E39A1C',
  lateLine: '#7A4E00',
  lateInk: '#8A5200',
  bad: '#A3123A',
} as const
