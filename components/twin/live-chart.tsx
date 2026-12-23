"use client"

import { useMemo, useState } from "react"
import { CartesianGrid, Legend, Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs"
import type { HistoryPoint } from "@/lib/twin"

const COLORS = ["#f97316", "#0ea5e9", "#22c55e", "#a855f7", "#eab308", "#ef4444"]
const MAX_POINTS = 300

export function LiveChart({ history, joints, stale }: { history: HistoryPoint[]; joints: string[]; stale: boolean }) {
  const [mode, setMode] = useState<"q" | "temp">("q")
  const [window_s, setWindow] = useState(60)

  const data = useMemo(() => {
    if (!history.length) return []
    const now = history[history.length - 1].t
    const pts = history.filter((p) => p.t >= now - window_s)
    const step = Math.max(1, Math.ceil(pts.length / MAX_POINTS))
    return pts
      .filter((p, i) => i % step === 0 || p.stale) // thinning out must not remove a gap
      .map((p) => {
        const row: Record<string, number | null> = { t: +(p.t - now).toFixed(2) }
        const src = mode === "q" ? p.q : p.temp
        joints.forEach((j, i) => (row[j] = p.stale ? null : src[i] ?? null)) // gaps, never invented values
        return row
      })
  }, [history, joints, mode, window_s])

  return (
    <Card>
      <CardHeader className="flex flex-row items-start justify-between gap-4 pb-2">
        <div>
          <CardTitle className="text-base">Live trends</CardTitle>
          <CardDescription>
            {stale ? <span className="text-amber-600">Not live: 0 s is the last sample received.</span> : "Stale or Bad samples are drawn as gaps."}
          </CardDescription>
        </div>
        <div className="flex gap-2">
          <Tabs value={mode} onValueChange={(v) => setMode(v as "q" | "temp")}>
            <TabsList>
              <TabsTrigger value="q">Position °</TabsTrigger>
              <TabsTrigger value="temp">Motor °C</TabsTrigger>
            </TabsList>
          </Tabs>
          <Tabs value={String(window_s)} onValueChange={(v) => setWindow(Number(v))}>
            <TabsList>
              <TabsTrigger value="30">30 s</TabsTrigger>
              <TabsTrigger value="60">60 s</TabsTrigger>
              <TabsTrigger value="120">2 min</TabsTrigger>
            </TabsList>
          </Tabs>
        </div>
      </CardHeader>
      <CardContent className="h-[260px]">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={data} margin={{ top: 4, right: 8, bottom: 0, left: -12 }}>
            <CartesianGrid strokeDasharray="3 3" opacity={0.3} />
            <XAxis dataKey="t" type="number" domain={[-window_s, 0]} tickFormatter={(v) => `${v}s`} fontSize={11} />
            <YAxis fontSize={11} domain={["auto", "auto"]} />
            <Tooltip formatter={(v: number) => (typeof v === "number" ? v.toFixed(2) : v)} labelFormatter={(l) => `${l} s`} />
            <Legend iconSize={8} wrapperStyle={{ fontSize: 11 }} />
            {joints.map((j, i) => (
              <Line key={j} dataKey={j} stroke={COLORS[i % COLORS.length]} dot={false} isAnimationActive={false} strokeWidth={1.5} connectNulls={false} />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </CardContent>
    </Card>
  )
}
