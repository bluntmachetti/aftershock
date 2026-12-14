import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { OrderOutcome, OrderRecordedEntry, OrderSettings } from '../../types'
import { api } from '../../lib/api'
import { ORDER_COLORS as C } from '../../lib/palette'
import {
  DEFAULT_SETTINGS, SEATS, feed, isSilent, lastActions, modelOf, repairStatus,
  seatName, summary,
} from '../../lib/orders'
import type { Mark } from '../../lib/orders'
import { OrderFlow } from './OrderFlow'
import { useOrderPlayback } from './useOrderPlayback'

const OWNER_LOST: Partial<OrderSettings> = { silent: 'platform', from_step: 3 }
const EXAMPLES: { title: string; settings: OrderSettings }[] = [
  { title: 'Repair owner lost, no backup', settings: { ...DEFAULT_SETTINGS, ...OWNER_LOST } },
  { title: 'Repair owner lost, backup steps in', settings: { ...DEFAULT_SETTINGS, ...OWNER_LOST, backup: true } },
  { title: 'Backup steps in, old playbook trusted', settings: { ...DEFAULT_SETTINGS, ...OWNER_LOST, backup: true, playbook: 'trust' } },
]
const MARKS: Record<Mark, { d: string; ink: string }> = {
  bad: { d: 'M-4 -4L4 4M4 -4L-4 4', ink: C.bad },
  good: { d: 'M-5 0L-1 4L5 -4', ink: C.action },
  plain: { d: 'M-1 0H1', ink: C.ink },
}
const focus = 'focus-visible:outline focus-visible:outline-[3px] focus-visible:outline-offset-2'
const button = `min-h-[44px] rounded-[5px] border cursor-pointer aria-disabled:cursor-default aria-disabled:opacity-50 ${focus}`
const quiet = { color: C.ink, background: C.panel, borderColor: C.line, outlineColor: C.good }
const panel = { background: C.panel }
const heading = 'm-0 text-[17px] leading-[1.3] font-semibold'

function Choice<T extends string | boolean>({ legend, name, value, options, onPick }: {
  legend: string; name: string; value: T; options: [T, string][]; onPick: (v: T) => void
}) {
  return (
    <fieldset className="border-0 m-0 p-0">
      <legend className="p-0 mb-[3px] text-sm font-semibold" style={{ color: C.muted }}>{legend}</legend>
      {options.map(([v, text]) => (
        <label key={String(v)} className="flex gap-2.5 items-start py-[5px] text-[15px] leading-[1.35] cursor-pointer">
          <input
            type="radio" name={name} checked={value === v} onChange={() => onPick(v)}
            className={`flex-none w-[18px] h-[18px] mt-px ${focus}`}
            style={{ accentColor: C.good, outlineColor: C.good }}
          />
          <span>{text}</span>
        </label>
      ))}
    </fieldset>
  )
}

function PlayButton({ onClick, children }: { onClick: () => void; children: ReactNode }) {
  return (
    <button
      type="button" onClick={onClick}
      className={`min-h-[44px] px-3 py-2 text-left text-[15px] leading-[1.3] font-medium rounded-[5px] flex gap-2.5 items-center ${focus}`}
      style={{ background: C.tint, color: C.ink, outlineColor: C.good }}
    >
      <svg width="11" height="13" viewBox="0 0 11 13" aria-hidden="true" className="flex-none">
        <path d="M0 0L11 6.5L0 13Z" fill={C.action} />
      </svg>
      <span>{children}</span>
    </button>
  )
}

function resultLine(o: OrderOutcome): string {
  const rest = summary(o).rest
  return `${o.on_time} of ${o.counted} on time${rest ? `, ${rest}` : ''}${o.unsafe ? '' : ', none unsafe'}`
}

/** `active` is false while another tab is on screen: the incident is kept, paused. */
export function OrderConsole({ active = true }: { active?: boolean }) {
  const p = useOrderPlayback(active)
  // Buttons that cannot be used now stay focusable (aria-disabled), so pressing one never
  // drops a keyboard user back to the top of the page.
  const mainButton = useRef<HTMLButtonElement>(null)
  const { settings, replay, step, done, loading, playing } = p
  const [recorded, setRecorded] = useState<OrderRecordedEntry[]>([])
  // Asked again on each return to the tab until it has been answered.
  const needList = active && recorded.length === 0
  useEffect(() => {
    if (!needList) return
    let live = true
    api.orderRecordedList().then((r) => { if (live) setRecorded(r) }).catch(() => {})
    return () => { live = false }
  }, [needList])

  const model = replay ? modelOf(replay.models) : null
  // The same incident with scripted agents, to set beside a finished recording.
  const [scripted, setScripted] = useState<{ id: string; outcome: OrderOutcome } | null>(null)
  const compareWith = done && replay?.id ? replay : null
  useEffect(() => {
    if (!compareWith?.id) return
    let live = true
    const id = compareWith.id
    api.orderRun(compareWith.settings)
      .then((r) => { if (live) setScripted({ id, outcome: r.outcome }) })
      .catch(() => {})
    return () => { live = false }
  }, [compareWith])

  const repair = replay ? repairStatus(replay, step) : { text: 'Not started', stuck: false }
  const progress = replay?.steps[step]?.repair.progress ?? 0
  const need = replay?.repair_steps ?? (settings.repair === 'long' ? 16 : 6)
  const actions = replay ? lastActions(replay, step) : {}
  const anySilent = !!replay?.settings.silent && step >= (replay.settings.from_step ?? Infinity)
  const canSilence = !!replay && !model && !done && !anySilent && !loading
  const result = replay && done ? summary(replay.outcome) : null
  const hint = !replay || !done || model ? null
    : settings.playbook === 'trust'
      ? { text: 'Replay, checking the playbook version', to: { ...settings, playbook: 'check' as const } }
      : settings.silent === 'platform' && !settings.backup && replay.outcome.on_time < replay.outcome.counted
        ? { text: 'Replay with a backup', to: { ...settings, backup: true } }
        : null
  const mainLabel = loading ? 'Loading' : !replay ? 'Start incident' : done ? 'Run again' : playing ? 'Pause' : 'Resume'
  const noSkip = !replay || done || loading
  const onMain = () => {
    if (loading) return
    if (!replay) void p.launch(settings)
    else if (!done) p.resume(!playing)
    else if (replay.id) void p.openRecorded(replay.id)
    else void p.launch(replay.settings)
  }

  return (
    <div
      className="h-full overflow-y-auto"
      style={{ background: C.page, color: C.ink, fontFamily: "'Hanken Grotesk', system-ui, sans-serif" }}
    >
      <div className="px-5 pt-3 flex flex-wrap gap-x-6 gap-y-1 justify-between items-baseline">
        <h1 className="m-0 text-[19px] leading-[1.3] font-semibold">Order recovery</h1>
        <span className="text-sm" data-testid="who-plays">
          {model && replay
            ? `Recorded AI run: ${model} played ${Object.keys(replay.models).map(seatName).sort().reverse().join(' and ')}. The other agents are scripted.`
            : 'Simulated incident with scripted agents'}
        </span>
      </div>
      <div className="px-5 pt-3 pb-6 flex flex-wrap gap-3.5 items-stretch">
        <section aria-label="Set up the incident" className="order-2 md:order-none flex-[1_1_250px] min-w-0 rounded-md p-4 flex flex-col gap-4" style={panel}>
          <div className="flex flex-col gap-2">
            <h2 className={heading}>Run an example</h2>
            {EXAMPLES.map((e) => <PlayButton key={e.title} onClick={() => void p.launch(e.settings)}>{e.title}</PlayButton>)}
          </div>
          {recorded.length > 0 && (
            <div className="flex flex-col gap-2">
              <h2 className={heading}>Watch AI models try it</h2>
              {recorded.map((r) => (
                <PlayButton key={r.id} onClick={() => void p.openRecorded(r.id)}>
                  {modelOf(r.models)}, {r.settings.backup ? 'backup allowed' : 'no backup'}
                </PlayButton>
              ))}
              <p className="m-0 text-[13px] leading-[1.45]" style={{ color: C.muted }}>
                One recorded run of each, with the repair owner lost. That is too few to say which model is better.
              </p>
            </div>
          )}
          <div className="flex flex-col gap-3">
            <h2 className={heading}>Or set up your own</h2>
            <Choice legend="If an agent goes silent" name="backup" value={settings.backup}
              options={[[false, 'Nobody can take its work'], [true, 'A backup can take over']]}
              onPick={(backup) => p.choose({ backup })} />
            <Choice legend="Recovery playbook" name="playbook" value={settings.playbook}
              options={[['none', 'None'], ['trust', 'Out of date, trusted as written'], ['check', 'Out of date, version checked first']]}
              onPick={(playbook) => p.choose({ playbook })} />
            <Choice legend="Repair needs" name="repair" value={settings.repair}
              options={[['short', '6 steps of work'], ['long', '16 steps of work']]}
              onPick={(r) => p.choose({ repair: r })} />
            <p className="m-0 text-[13px] leading-[1.45]" style={{ color: C.muted }}>
              Changing a setting clears the current incident. Press Start, then silence an agent whenever you like.
            </p>
          </div>
        </section>

        <section aria-label="Incident" className="order-1 md:order-none flex-[999_1_620px] min-w-0 rounded-md p-4 flex flex-col gap-3" style={panel}>
          <div className="flex flex-wrap gap-2.5 items-center">
            <button
              type="button" ref={mainButton} onClick={onMain} aria-disabled={loading}
              className={`${button} min-w-[138px] px-[18px] text-base font-semibold`}
              style={hint ? { ...quiet, borderColor: C.action } : { color: C.panel, background: C.action, borderColor: C.action, outlineColor: C.good }}
            >{mainLabel}</button>
            <button type="button" onClick={() => { if (!noSkip) p.skip() }} aria-disabled={noSkip} className={`${button} px-3.5 text-[15px] font-medium`} style={quiet}>Skip to end</button>
            <button type="button" onClick={() => p.setFast(!p.fast)} className={`${button} px-3.5 text-[15px] font-medium`} style={quiet}>{p.fast ? 'Speed: fast' : 'Speed: normal'}</button>
            <label className="flex-[1_1_220px] flex items-center gap-3 min-h-[44px]">
              <span className="flex-none w-[158px] text-[15px] font-semibold" data-testid="step">
                {replay ? `Step ${step} of ${p.last}${!playing && !done && !loading ? ', paused' : ''}` : 'Ready to start'}
              </span>
              <input
                type="range" min={0} max={replay ? p.last : 39} value={Math.max(step, 0)} disabled={!replay || loading}
                onChange={(e) => p.goTo(Number(e.target.value))} aria-label="Go back to an earlier step"
                className={`flex-1 min-w-[80px] ${focus}`} style={{ accentColor: C.action, outlineColor: C.good }}
              />
            </label>
          </div>
          {p.error && <p role="alert" className="m-0 text-[15px] font-semibold" style={{ color: C.bad }}>{p.error}</p>}
          {/* Always present, so that a screen reader announces the result when it arrives. */}
          <div role="status" className="empty:-mt-3">{replay && result && (
            <div className="flex flex-wrap gap-x-5 gap-y-2.5 items-center justify-between px-3.5 py-3 rounded-[5px]" style={{ background: C.ink, color: C.panel }}>
              <span className="text-lg leading-[1.35] font-semibold">
                {result.head}
                <span className="block text-[15px] font-normal">{result.rest}</span>
                {compareWith && scripted && scripted.id === compareWith.id && (
                  <span className="block text-[15px] font-normal" data-testid="scripted-result">
                    Scripted agents in the same incident: {resultLine(scripted.outcome)}
                  </span>
                )}
              </span>
              {(hint || model) && (
                <button
                  type="button" onClick={() => {
                    mainButton.current?.focus() // this button goes away with the result
                    void p.launch(hint ? hint.to : replay.settings)
                  }}
                  className={`${button} px-4 text-[15px] font-semibold border-0`} style={{ ...quiet, outlineColor: C.late }}
                >{hint ? hint.text : 'Replay with scripted agents'}</button>
              )}
            </div>
          )}</div>
          <OrderFlow replay={replay} step={step} />
          <div className="border-t pt-3 flex flex-wrap gap-x-4 gap-y-2 items-center" style={{ borderColor: C.hair }}>
            <span className="text-[15px] font-semibold">Main route repair</span>
            <span aria-hidden="true" className="flex-[1_1_180px] flex gap-[3px] h-3.5">
              {Array.from({ length: need }, (_, i) => (
                <span key={i} className="flex-1 rounded-sm" style={{ background: i >= progress ? C.empty : repair.stuck ? C.line : C.good }} />
              ))}
            </span>
            <span className="text-[15px]">{progress} of {need}</span>
            <span className="flex-[1_1_240px] text-[15px] font-semibold" data-testid="repair" style={{ color: repair.stuck ? C.bad : C.ink }}>{repair.text}</span>
          </div>
          <section aria-label="The team" className="flex flex-col gap-2 border-t pt-3" style={{ borderColor: C.hair }}>
            <div className="flex flex-wrap gap-x-3.5 items-baseline">
              <h2 className={heading}>The team</h2>
              <span className="text-sm" style={{ color: C.muted }}>
                {model ? 'This is a recording, so agents cannot be silenced.' : 'While the incident runs, silence any one agent.'}
              </span>
            </div>
            <div className="grid gap-2" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(170px, 1fr))' }}>
              {SEATS.map((seat) => {
                const off = !!replay && isSilent(replay.settings, step, seat.id)
                const ai = replay?.models[seat.id]
                return (
                  <div
                    key={seat.id} data-testid={`seat-${seat.id}`}
                    className="rounded-[5px] px-2.5 py-2 flex flex-col gap-0.5"
                    style={{ background: off ? C.off : C.panel, border: off ? `2px dashed ${C.bad}` : `1px solid ${C.edge}`, minHeight: model ? 92 : 124 }}
                  >
                    <strong className="text-[15px] leading-[1.3] font-semibold">{seat.name}</strong>
                    <span className="text-[13px] leading-[1.35]" style={{ color: C.muted }}>{seat.duty}</span>
                    {ai && <span className="text-[13px] leading-[1.35] font-semibold" style={{ color: C.action }}>AI model: {ai}</span>}
                    <span className="text-[13.5px] leading-[1.35] font-semibold" style={{ color: off ? C.bad : C.ink }}>
                      {off ? `Silent since step ${replay!.settings.from_step}` : !replay ? 'Ready' : actions[seat.id] ?? 'Watching'}
                    </span>
                    {!model && (
                      <button
                        type="button" aria-disabled={!canSilence} onClick={() => { if (canSilence) p.silence(seat.id) }}
                        aria-label={off ? `Silenced: ${seat.name}` : `Silence ${seat.name}`}
                        className={`${button} mt-auto text-sm font-semibold aria-disabled:opacity-100`}
                        style={{ background: 'transparent', outlineColor: C.good, color: canSilence ? C.bad : C.muted, borderColor: canSilence ? C.bad : C.edge }}
                      >{off ? 'Silenced' : 'Silence'}</button>
                    )}
                  </div>
                )
              })}
            </div>
          </section>
        </section>

        <section aria-label="Events and past runs" className="order-3 md:order-none flex-[1_1_260px] min-w-0 rounded-md p-4 flex flex-col gap-2.5" style={panel}>
          <h2 className={heading}>What is happening</h2>
          {!replay && (
            <p className="m-0 text-[15px] leading-normal" style={{ color: C.muted }}>
              An order system is about to lose its main release route. Seven agents must repair it and keep 55 orders moving. Start the incident, then silence one of them to see who copes.
            </p>
          )}
          <ol tabIndex={0} aria-label="Events, newest first" className={`list-none m-0 p-0 flex-[1_1_260px] h-[260px] overflow-y-auto flex flex-col gap-[9px] ${focus}`} style={{ outlineColor: C.good }}>
            {replay && feed(replay, step).map((f, i, all) => (
              // Newest first: counting from the end keeps a line's key as the list grows.
              <li key={all.length - i} className="flex gap-[7px] text-sm leading-[1.4]">
                <span className="flex-none w-12" style={{ color: C.muted }}>Step {f.step}</span>
                <svg width="14" height="18" viewBox="-7 -9 14 18" aria-hidden="true" className="flex-none">
                  <path d={MARKS[f.mark].d} fill="none" stroke={MARKS[f.mark].ink} strokeWidth={2} />
                </svg>
                <span style={{ color: MARKS[f.mark].ink, fontWeight: f.mark === 'plain' ? 400 : 600 }}>
                  {f.text}
                  {f.reason && <span className="block font-normal" style={{ color: C.muted }}>Its stated reason: “{f.reason}”</span>}
                </span>
              </li>
            ))}
          </ol>
          {p.history.length > 0 && (
            <div className="border-t pt-2.5 flex flex-col gap-1.5" style={{ borderColor: C.hair }}>
              <h2 className={heading}>Your runs</h2>
              {p.history.map((r) => (
                <button key={r.key} type="button" onClick={() => p.reopen(r)} className={`flex gap-2.5 justify-between items-start min-h-[44px] py-1.5 text-left ${focus}`} style={{ outlineColor: C.good }}>
                  <span className="text-[13px] leading-[1.35]">{r.text}</span>
                  <span className="flex-none text-right text-sm font-semibold leading-[1.35]">
                    {r.outcome.on_time} of {r.outcome.counted}
                    <span className="block text-[13px] font-normal" style={{ color: r.outcome.unsafe ? C.bad : C.muted }}>
                      {r.outcome.unsafe ? `${r.outcome.unsafe} unsafe` : 'none unsafe'}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          )}
        </section>
      </div>
    </div>
  )
}
