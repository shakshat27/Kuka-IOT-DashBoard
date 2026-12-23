"use client"

import { useCallback, useEffect, useMemo, useState } from "react"
import { Activity, AlertTriangle, CheckCircle2, FlaskConical, RotateCcw, Waves } from "lucide-react"
import { Area, CartesianGrid, ComposedChart, Line, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { api } from "@/lib/twin"

type Feature = { level: string; state: string; score: number | null; value: number | null; expected: number | null; learned: boolean }
type Scope = { level: string; judged: number; judgeable: number; features: Record<string, Feature>; hard_limits?: string[] }
type Sig = { value: any; good: boolean; status: string; unit: string | null; joint?: string | null }
type Condition = {
  stale: boolean
  storage_error: string | null
  baseline_wait: string | null
  learning: boolean
  baseline_done: number
  baseline_needed: number
  window_s: number
  thresholds: { watch_z: number; alarm_z: number; persist_windows: number }
  scopes: Record<string, Scope>
  discovery: Record<string, string>
  vibration_configured: boolean
  external: Record<string, { simulated: boolean; stale: boolean; signals: Record<string, Sig>; connection: { state: string; endpoint: string } }>
  controller: Record<string, Sig>
  robot: Record<string, Sig>
}
type EventRow = { id: number; t: number; level: string; scope: string; feature: string | null; message: string }
type Point = { t: number; mean: number; min: number; max: number }

const LEVEL_STYLE: Record<string, string> = {
  ok: "bg-emerald-600 hover:bg-emerald-600",
  watch: "bg-amber-500 hover:bg-amber-500",
  alarm: "bg-red-600 hover:bg-red-600",
  info: "bg-sky-600 hover:bg-sky-600",
}

// why a feature has no score right now
const STATE_LABEL: Record<string, string> = {
  learning: "learning",
  warming_up: "building history",
  not_comparable: "outside learned range",
  no_data: "no data",
  no_baseline: "no baseline",
}

// OPC 40010-1 OperationalModeEnumeration
const OPERATIONAL_MODE = ["other", "manual, reduced speed (T1)", "manual, high speed (T2)", "automatic", "automatic external"]

const FEATURE_LABEL: Record<string, string> = {
  motor_temperature: "Motor temp vs load",
  effective_load_rate: "Effective load vs speed",
  v_rms: "Vibration RMS vs speed",
  kurtosis: "Vibration impulsiveness (kurtosis)",
  cabinet_fan_speed: "Cabinet fan speed",
  temperature: "Cabinet temperature",
}

function fmt(v: unknown, d = 2) {
  if (typeof v === "boolean") return v ? "yes" : "no"
  if (typeof v === "number" && Number.isFinite(v)) return v.toFixed(d)
  if (typeof v === "string") return v
  return "—"
}

function LevelBadge({ level }: { level: string }) {
  const style = LEVEL_STYLE[level]
  return (
    <Badge variant={style ? "default" : "outline"} className={`${style ?? ""} uppercase`}>
      {level}
    </Badge>
  )
}

/** Values read from OPC UA. Without a live link they are history, and are not shown as if they were current. */
function SignalRows({ signals, stale }: { signals: Record<string, Sig>; stale: boolean }) {
  return (
    <tbody>
      {Object.entries(signals).map(([k, s]) => (
        <tr key={k} className="border-t">
          <td className="py-1 text-muted-foreground">{k.replaceAll("_", " ")}</td>
          <td className="py-1 text-right tabular-nums">
            {s.status === "NotOffered" ? (
              <span className="text-muted-foreground">not offered</span>
            ) : stale ? (
              <span className="text-amber-600">not live</span>
            ) : !s.good ? (
              <span className="text-red-600">{s.status}</span>
            ) : k === "start_up_time" ? (
              new Date(s.value * 1000).toLocaleString()
            ) : k === "operational_mode" ? (
              OPERATIONAL_MODE[s.value] ?? String(s.value)
            ) : (
              `${fmt(s.value, k.endsWith("rms") || k.endsWith("kurtosis") ? 2 : 1)} ${s.unit ?? ""}`
            )}
          </td>
        </tr>
      ))}
    </tbody>
  )
}

export function HealthPanel({ joints, stale }: { joints: string[]; stale: boolean }) {
  const [c, setC] = useState<Condition | null>(null)
  const [events, setEvents] = useState<EventRow[]>([])
  const [signals, setSignals] = useState<string[]>([])
  const [signal, setSignal] = useState("joint.A3.motor_temperature")
  const [hours, setHours] = useState(1)
  const [trend, setTrend] = useState<{ now: number; point_s: number; points: Point[] } | null>(null)
  const [sim, setSim] = useState<{ wear: any[] } | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [wearAxis, setWearAxis] = useState(3)

  const refresh = useCallback(async () => {
    try {
      const [cond, ev, sg] = await Promise.all([
        api<Condition>("/api/condition"),
        api<{ events: EventRow[] }>("/api/condition/events?limit=50"),
        api<{ signals: string[] }>("/api/condition/signals"),
      ])
      setC(cond)
      setEvents(ev.events)
      setSignals(sg.signals)
      setError(null)
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e))
    }
    api<{ wear: any[] }>("/api/sim").then(setSim, () => setSim(null))
  }, [])

  useEffect(() => {
    refresh()
    const t = setInterval(refresh, 3000)
    return () => clearInterval(t)
  }, [refresh])

  useEffect(() => {
    let alive = true
    const load = () =>
      api<{ now: number; point_s: number; points: Point[] }>(`/api/condition/trend?signal=${encodeURIComponent(signal)}&hours=${hours}`).then(
        (r) => alive && setTrend(r),
        () => alive && setTrend(null),
      )
    load()
    const t = setInterval(load, 5000)
    return () => {
      alive = false
      clearInterval(t)
    }
  }, [signal, hours])

  const chart = useMemo(() => {
    if (!trend) return []
    const rows: { t: number; mean: number | null; band: [number, number] | null }[] = []
    trend.points.forEach((p, i) => {
      const prev = trend.points[i - 1]
      // nothing was recorded in between: break the line instead of drawing a value nobody measured
      if (prev && p.t - prev.t > 1.5 * trend.point_s) rows.push({ t: (prev.t + trend.point_s - trend.now) / 60, mean: null, band: null })
      rows.push({ t: +((p.t - trend.now) / 60).toFixed(2), mean: p.mean, band: [p.min, p.max] })
    })
    return rows
  }, [trend])

  const scopes = [...joints, "controller"]
  const notOffered = c ? Object.entries(c.discovery).filter(([, v]) => !v.startsWith("ns=")) : []
  const offered = c ? Object.entries(c.discovery).filter(([, v]) => v.startsWith("ns=")).length : 0
  const external = Object.entries(c?.external ?? {})
  // the last answer from the API is only current while both the stream and the controller link are
  const old = stale || !!error || (c?.stale ?? true)

  const post = async (path: string, body?: object) => {
    try {
      await api(path, { method: "POST", body: body ? JSON.stringify(body) : undefined })
      refresh()
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e))
    }
  }

  return (
    <div className="space-y-4">
      {error && <p className="rounded-md bg-red-500/10 p-2 text-sm text-red-600">{error}</p>}
      {c && old && (
        <p className="rounded-md border border-amber-500/40 bg-amber-500/10 p-2 text-sm">
          <b>No live controller data.</b> Levels below are the last known ones, not the robot&apos;s present state.
        </p>
      )}
      {c?.storage_error && (
        <p className="rounded-md bg-red-500/10 p-2 text-sm text-red-600">Trends and events are not being saved: {c.storage_error}</p>
      )}

      <Card>
        <CardHeader className="flex flex-row items-start justify-between gap-4 pb-3">
          <div>
            <CardTitle className="flex items-center gap-2 text-base">
              <Activity className="h-4 w-4" /> Condition monitoring
            </CardTitle>
            <CardDescription>
              Each feature is compared with what this robot did when healthy, at the same speed and load. Early warning, not a
              remaining-life prediction.
            </CardDescription>
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              if (confirm("Forget the learned healthy baseline and relearn from now? Do this after maintenance or a program change."))
                post("/api/condition/baseline/reset")
            }}
          >
            <RotateCcw className="mr-1 h-4 w-4" /> Relearn baseline
          </Button>
        </CardHeader>
        <CardContent className="space-y-3 text-sm">
          {c?.learning ? (
            <div>
              <div className="mb-1 flex justify-between text-xs text-muted-foreground">
                <span>
                  Learning healthy baseline ({c.window_s}s windows){c.baseline_wait ? `: on hold, ${c.baseline_wait}` : "…"}
                </span>
                <span>
                  {c.baseline_done}/{c.baseline_needed}
                </span>
              </div>
              <div className="h-2 rounded bg-muted">
                <div className="h-2 rounded bg-sky-500" style={{ width: `${(100 * c.baseline_done) / Math.max(1, c.baseline_needed)}%` }} />
              </div>
            </div>
          ) : (
            c && (
              <p className="flex items-center gap-1 text-xs text-muted-foreground">
                <CheckCircle2 className="h-3 w-3 text-emerald-600" /> Monitoring. WATCH at {c.thresholds.watch_z}σ, ALARM at{" "}
                {c.thresholds.alarm_z}σ, after {c.thresholds.persist_windows} windows in a row.
              </p>
            )
          )}
          <div className={`grid gap-3 sm:grid-cols-2 lg:grid-cols-4 ${old ? "opacity-60" : ""}`}>
            {scopes.map((s) => {
              const sc = c?.scopes[s]
              return (
                <div key={s} className="rounded-md border p-3">
                  <div className="mb-2 flex items-center justify-between">
                    <span className="font-medium">{s === "controller" ? "Controller" : `Axis ${s}`}</span>
                    <LevelBadge level={!sc || (old && ["ok", "partial"].includes(sc.level)) ? "unknown" : sc.level} />
                  </div>
                  {sc?.level === "partial" && !old && (
                    <p className="mb-1 text-xs text-amber-600">
                      No problem seen, but only {sc.judged} of {sc.judgeable} features could be judged.
                    </p>
                  )}
                  {sc?.hard_limits?.map((m) => (
                    <p key={m} className="mb-1 text-xs text-red-600">
                      {m}
                    </p>
                  ))}
                  <ul className="space-y-1 text-xs">
                    {Object.entries(sc?.features ?? {}).map(([k, f]) => (
                      <li key={k} className="flex items-center justify-between gap-2" title={k}>
                        <span className="truncate text-muted-foreground">{FEATURE_LABEL[k] ?? k}</span>
                        <span className={`tabular-nums ${f.level === "alarm" ? "text-red-600" : f.level === "watch" ? "text-amber-600" : ""}`}>
                          {f.score !== null ? `${f.score.toFixed(1)}σ` : STATE_LABEL[f.state] ?? f.state}
                        </span>
                      </li>
                    ))}
                    {sc && Object.keys(sc.features).length === 0 && <li className="text-muted-foreground">no features</li>}
                  </ul>
                </div>
              )
            })}
          </div>
        </CardContent>
      </Card>

      <div className="grid gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <Card>
          <CardHeader className="flex flex-row items-start justify-between gap-2 pb-2">
            <div>
              <CardTitle className="text-base">Long-term trend</CardTitle>
              <CardDescription>Per-bucket mean with min–max band. Only Good, fresh values are stored.</CardDescription>
            </div>
            <div className="flex gap-2">
              <select className="h-9 max-w-[240px] rounded-md border bg-background px-2 text-sm" value={signal} onChange={(e) => setSignal(e.target.value)}>
                {(signals.length ? signals : [signal]).map((s) => (
                  <option key={s}>{s}</option>
                ))}
              </select>
              <select className="h-9 rounded-md border bg-background px-2 text-sm" value={hours} onChange={(e) => setHours(Number(e.target.value))}>
                <option value={0.25}>15 min</option>
                <option value={1}>1 h</option>
                <option value={24}>24 h</option>
                <option value={168}>7 days</option>
                <option value={720}>30 days</option>
              </select>
            </div>
          </CardHeader>
          <CardContent className="h-[260px]">
            {chart.length < 2 ? (
              <p className="flex h-full items-center justify-center text-sm text-muted-foreground">Not enough data yet for this signal.</p>
            ) : (
              <ResponsiveContainer width="100%" height="100%">
                <ComposedChart data={chart} margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.3} />
                  <XAxis dataKey="t" type="number" domain={["dataMin", 0]} tickFormatter={(v) => (Math.abs(chart[0]?.t ?? 0) < 5 ? `${(v * 60).toFixed(0)}s` : `${v.toFixed(0)}m`)} fontSize={11} />
                  <YAxis fontSize={11} domain={["auto", "auto"]} />
                  <Tooltip formatter={(v: any) => (Array.isArray(v) ? v.map((x) => x.toFixed(2)).join(" – ") : Number(v).toFixed(2))} labelFormatter={(l) => `${l} min`} />
                  <Area dataKey="band" connectNulls={false} stroke="none" fill="#f97316" fillOpacity={0.15} isAnimationActive={false} />
                  <Line dataKey="mean" connectNulls={false} stroke="#f97316" dot={false} strokeWidth={1.5} isAnimationActive={false} />
                </ComposedChart>
              </ResponsiveContainer>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-base">Events</CardTitle>
            <CardDescription>State changes only; nothing repeats while a condition persists.</CardDescription>
          </CardHeader>
          <CardContent className="max-h-[260px] space-y-1 overflow-y-auto text-xs">
            {events.length === 0 && <p className="text-muted-foreground">No events yet.</p>}
            {events.map((e) => (
              <div key={e.id} className="flex gap-2 border-b py-1 last:border-0">
                <Badge className={`${LEVEL_STYLE[e.level] ?? ""} h-5 shrink-0 uppercase`}>{e.level}</Badge>
                <div>
                  <div className="text-muted-foreground">{new Date(e.t * 1000).toLocaleString()}</div>
                  <div>{e.message}</div>
                </div>
              </div>
            ))}
          </CardContent>
        </Card>
      </div>

      <div className="grid gap-4 lg:grid-cols-3">
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="flex items-center gap-2 text-base">
              <Waves className="h-4 w-4" /> Vibration
            </CardTitle>
            <CardDescription>OPC 40010 has no vibration data; it comes from added sensors.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            {!c?.vibration_configured ? (
              <p className="rounded-md bg-muted p-2 text-xs">
                No vibration sensor configured. Add an edge vibration sensor (for example an IO-Link sensor behind an OPC UA gateway) under{" "}
                <code>external_sources</code> in the config.
              </p>
            ) : (
              <>
                {external.map(([name, src]) => (
                  <div key={name}>
                    <div className="flex gap-2">
                      <Badge variant="outline">{name}</Badge>
                      {src.simulated && <Badge variant="outline" className="border-amber-500 text-amber-700">simulated sensors</Badge>}
                      <Badge variant="outline">{src.stale || stale || error ? "stale" : src.connection.state}</Badge>
                    </div>
                    <table className="w-full text-xs">
                      <SignalRows signals={src.signals} stale={src.stale || stale || !!error} />
                    </table>
                  </div>
                ))}
              </>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-base">Controller &amp; safety</CardTitle>
            <CardDescription>OPC 40010 ControllerType / SafetyStates, as offered.</CardDescription>
          </CardHeader>
          <CardContent>
            <table className="w-full text-xs">
              <SignalRows signals={{ ...(c?.controller ?? {}), ...(c?.robot ?? {}) }} stale={old} />
            </table>
          </CardContent>
        </Card>

        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-base">What this controller offers</CardTitle>
            <CardDescription>Optional OPC 40010 signals, found by standard name.</CardDescription>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <p>
              <b>{offered}</b> found, <b>{notOffered.length}</b> not offered.
            </p>
            {notOffered.length > 0 && (
              <ul className="max-h-28 overflow-y-auto text-muted-foreground">
                {notOffered.map(([k, v]) => (
                  <li key={k}>
                    {k}: {v}
                  </li>
                ))}
              </ul>
            )}
            {sim && (
              <div className="mt-3 space-y-2 rounded-md border border-amber-500/50 bg-amber-500/10 p-2">
                <div className="flex items-center gap-1 font-medium">
                  <FlaskConical className="h-3 w-3" /> Simulator controls (demo only)
                </div>
                <div className="flex flex-wrap items-center gap-2">
                  <span>Gearbox wear on</span>
                  <select className="h-7 rounded border bg-background px-1" value={wearAxis} onChange={(e) => setWearAxis(Number(e.target.value))}>
                    {[1, 2, 3, 4, 5, 6].map((a) => (
                      <option key={a} value={a}>
                        A{a}
                      </option>
                    ))}
                  </select>
                  <Button size="sm" variant="outline" className="h-7" onClick={() => post("/api/sim/wear", { kind: "gearbox", axis: wearAxis, ramp_s: 180, severity: 0.6 })}>
                    Inject
                  </Button>
                  <Button size="sm" variant="outline" className="h-7" onClick={() => post("/api/sim/wear", { kind: "fan", ramp_s: 180, severity: 0.5 })}>
                    Fail fan
                  </Button>
                  <Button size="sm" variant="ghost" className="h-7" onClick={() => post("/api/sim/wear/clear")}>
                    Heal
                  </Button>
                </div>
                {sim.wear.length > 0 && (
                  <p className="flex items-center gap-1 text-amber-700">
                    <AlertTriangle className="h-3 w-3" /> {sim.wear.map((w) => (w.kind === "fan" ? "fan" : `A${w.axis} gearbox`)).join(", ")} wearing
                  </p>
                )}
                <p className="text-muted-foreground">Vibration sensors exist on A1–A3 only. Wear on A4–A6 shows up in temperature and load.</p>
              </div>
            )}
          </CardContent>
        </Card>
      </div>
    </div>
  )
}
