"use client"

import Link from "next/link"
import { useEffect, useMemo, useState } from "react"
import { Pause, Play } from "lucide-react"
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { Badge } from "@/components/ui/badge"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Slider } from "@/components/ui/slider"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { api } from "@/lib/twin"

type Operation = { id: string; unseen: boolean; recordings: number; last_cycle: number; alarm: (number | null)[]; found: boolean; false_alarms: number[] }
type Summary = { robot: string; source: string; license: string; designed_on: string; damaged_joint: number; not_judged: number; operations: Operation[] }
type Replay = { id: string; cycle: number[]; share: number[][]; limit_nm: number[]; alarm: (number | null)[] }

const COLORS = ["#f97316", "#0ea5e9", "#22c55e", "#a855f7", "#eab308", "#ef4444"]
const JOINTS = [0, 1, 2, 3, 4, 5]
const ARM: [number, number][] = [[70, 205], [70, 150], [105, 75], [165, 62], [225, 50], [262, 72]] // a drawing, not to scale
const n = (v: number) => v.toLocaleString("en")

function Arm({ share, alarmed }: { share: number[]; alarmed: boolean[] }) {
  const color = (i: number) => (alarmed[i] ? "#dc2626" : share[i] > 0.5 ? "#f59e0b" : "#10b981")
  return (
    <svg viewBox="30 25 280 205" className="mx-auto w-full max-w-[280px]" role="img"
      aria-label={alarmed.some(Boolean) ? `Alarm on joint ${JOINTS.filter((i) => alarmed[i]).map((i) => i + 1).join(", ")}` : "No joint in alarm"}>
      <rect x="35" y="210" width="70" height="14" rx="3" className="fill-muted-foreground/40" />
      <polyline points={[...ARM, [290, 100]].map((p) => p.join(",")).join(" ")} fill="none" strokeWidth="20" strokeLinecap="round" strokeLinejoin="round" className="stroke-muted-foreground/25" />
      {ARM.map(([x, y], i) => (
        <g key={i}>
          {alarmed[i] && <circle cx={x} cy={y} r="24" fill="none" stroke="#dc2626" strokeWidth="3" className="motion-safe:animate-pulse" />}
          <circle cx={x} cy={y} r="15" fill={color(i)} />
          <text x={x} y={y + 5} textAnchor="middle" fontSize="13" fontWeight="600" fill="#fff">J{i + 1}</text>
        </g>
      ))}
    </svg>
  )
}

export function WearReplay() {
  const [summary, setSummary] = useState<Summary | null>(null)
  const [op, setOp] = useState<string | null>(null)
  const [data, setData] = useState<Replay | null>(null)
  const [at, setAt] = useState(0)
  const [playing, setPlaying] = useState(false)
  const [view, setView] = useState<"life" | "end">("life")
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    api<Summary>("/api/wear").then((s) => {
      setSummary(s)
      setOp(s.operations.find((o) => o.unseen && o.found)?.id ?? s.operations[0].id)
    }).catch((e) => setError(e.message))
  }, [])
  useEffect(() => {
    if (!op) return
    let current = true
    api<Replay>(`/api/wear/${op}`).then((r) => {
      if (!current) return
      setData(r)
      setAt(0)
      setPlaying(true)
      setError(null)
    }).catch((e) => current && setError(e.message))
    return () => { current = false }
  }, [op])

  const last = data ? data.cycle.length - 1 : 0
  useEffect(() => {
    if (!playing) return
    const timer = setInterval(() => setAt((i) => Math.min(last, i + 3)), 60)
    return () => clearInterval(timer)
  }, [playing, last])
  useEffect(() => { if (at >= last && last > 0) setPlaying(false) }, [at, last])

  const rows = useMemo(() => (data ? data.cycle.map((c, k) => ({ c, ...Object.fromEntries(JOINTS.map((j) => [`J${j + 1}`, k <= at ? data.share[k][j] : null])) })) : []), [data, at])
  const cycle = data?.cycle[at] ?? 0
  const alarmed = JOINTS.map((j) => data?.alarm[j] != null && data.alarm[j]! <= cycle)
  const from = view === "end" && data ? data.cycle[last] - 4000 : 0
  const unseen = summary?.operations.filter((o) => o.unseen) ?? []

  return (
    <div className="container mx-auto space-y-4 p-4 md:p-6">
      <div>
        <Link href="/" className="text-sm text-muted-foreground underline-offset-4 hover:underline">← Live twin</Link>
        <h1 className="text-2xl font-bold">Which joint is wearing out?</h1>
        <p className="max-w-3xl text-sm text-muted-foreground">
          Real data: a {summary?.robot ?? "six-axis robot"} ran until one gearbox, with its grease removed, wore out. The detector only sees motion and motor torque.
          It is a different robot from the one on the live page.
        </p>
      </div>
      {error && <div role="alert" className="rounded-md border border-red-500/40 bg-red-500/10 p-3 text-sm">{error}</div>}
      <div className="grid gap-4 md:grid-cols-[2fr_3fr] lg:grid-cols-[1fr_2fr]">
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-base">Cycle {n(cycle)}</CardTitle>
            <CardDescription>
              {alarmed.some(Boolean)
                ? <span className="font-semibold text-red-600">Alarm on {JOINTS.filter((i) => alarmed[i]).map((i) => `J${i + 1}`).join(", ")}</span>
                : cycle < 20000 ? "Learning what healthy looks like" : "No joint in alarm"}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3">
            <Arm share={data?.share[at] ?? [0, 0, 0, 0, 0, 0]} alarmed={alarmed} />
            <div className="flex items-center gap-3">
              <Button size="sm" variant="outline" disabled={!data} aria-label={playing ? "Pause" : "Play"}
                onClick={() => { if (!playing && at >= last) setAt(0); setPlaying(!playing) }}>
                {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
              </Button>
              <Slider aria-label="Position in the robot's life" value={[at]} max={last || 1} step={1} onValueChange={([v]) => { setPlaying(false); setAt(v) }} />
            </div>
          </CardContent>
        </Card>
        <Card>
          <CardHeader className="flex flex-row items-start justify-between gap-4 pb-2">
            <div>
              <CardTitle className="text-base">Extra friction, as a share of each joint&apos;s limit</CardTitle>
              <CardDescription>1 is the limit. What all joints share, such as warm grease, is already removed.</CardDescription>
            </div>
            <Tabs value={view} onValueChange={(v) => setView(v as "life" | "end")}>
              <TabsList><TabsTrigger value="life">Whole life</TabsTrigger><TabsTrigger value="end">Last 4,000</TabsTrigger></TabsList>
            </Tabs>
          </CardHeader>
          <CardContent>
            <div className="h-[300px]">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={rows} margin={{ top: 8, right: 12, bottom: 0, left: -16 }}>
                  <CartesianGrid strokeDasharray="3 3" opacity={0.3} />
                  <XAxis dataKey="c" type="number" domain={[from, data?.cycle[last] ?? 1]} allowDataOverflow tickFormatter={(v) => n(Math.round(v))} fontSize={11} />
                  <YAxis fontSize={11} domain={[-1.5, 4]} allowDataOverflow />
                  <Tooltip labelFormatter={(v) => `cycle ${n(Number(v))}`} />
                  <ReferenceLine y={1} stroke="#dc2626" strokeDasharray="6 4" label={{ value: "limit", position: "insideTopLeft", fontSize: 11, fill: "#dc2626" }} />
                  {JOINTS.map((j) => <Line key={j} dataKey={`J${j + 1}`} stroke={COLORS[j]} strokeWidth={alarmed[j] ? 3 : 1.4} dot={false} isAnimationActive={false} />)}
                </LineChart>
              </ResponsiveContainer>
            </div>
            <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
              {JOINTS.map((j) => (
                <li key={j} className="flex items-center gap-1.5">
                  <span className="h-2.5 w-2.5 rounded-sm" style={{ background: COLORS[j] }} />J{j + 1} <span className="tabular-nums text-muted-foreground">{(data?.share[at]?.[j] ?? 0).toFixed(2)}</span>
                </li>
              ))}
            </ul>
          </CardContent>
        </Card>
      </div>
      {summary && (
        <Card>
          <CardHeader className="pb-2">
            <CardTitle className="text-base">
              Worn joint found in {unseen.filter((o) => o.found).length} of {unseen.length} motions the detector was never tuned on; false alarms in {unseen.filter((o) => o.false_alarms.length).length}
            </CardTitle>
            <CardDescription>The same robot and the same worn joint each time, seen through different motions. {summary.not_judged} more partial motions couldn&apos;t be judged, because joint 4 stands still in them. Pick one to replay it.</CardDescription>
          </CardHeader>
          <CardContent className="overflow-x-auto">
            <table className="w-full text-sm">
              <thead><tr className="text-left text-xs text-muted-foreground">
                <th className="py-1 pr-4 font-medium">Motion</th><th className="pr-4 font-medium">J{summary.damaged_joint} alarm at cycle</th><th className="pr-4 font-medium">Cycles before the end</th><th className="font-medium">False alarms</th>
              </tr></thead>
              <tbody>
                {summary.operations.map((o) => {
                  const a = o.alarm[summary.damaged_joint - 1]
                  return (
                    <tr key={o.id} className={`border-t ${o.id === op ? "bg-muted" : ""}`}>
                      <td className="py-1.5 pr-4"><button className="underline underline-offset-4" aria-pressed={o.id === op} onClick={() => setOp(o.id)}>{o.id}</button>{!o.unseen && <Badge variant="outline" className="ml-2">used for tuning</Badge>}</td>
                      <td className="pr-4 tabular-nums">{a == null ? "missed" : n(a)}</td>
                      <td className="pr-4 tabular-nums">{a == null ? "" : n(o.last_cycle - a)}</td>
                      <td className={o.false_alarms.length ? "font-semibold text-red-600" : "text-muted-foreground"}>{o.false_alarms.length ? o.false_alarms.map((j) => `J${j} at ${n(o.alarm[j - 1]!)}`).join(", ") : "none"}</td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
            <p className="mt-3 text-xs text-muted-foreground">Data worked out from {summary.source}. Licence {summary.license}.</p>
          </CardContent>
        </Card>
      )}
    </div>
  )
}
