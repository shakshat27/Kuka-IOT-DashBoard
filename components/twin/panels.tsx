"use client"

import { AlertTriangle, CheckCircle2, CircleSlash, Loader2, Lock } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import type { Snapshot, StreamStatus } from "@/lib/twin"

function fmt(v: unknown, digits = 2): string {
  return typeof v === "number" && Number.isFinite(v) ? v.toFixed(digits) : "—"
}

function since(ts: number | null): string {
  if (!ts) return "—"
  const s = Math.max(0, Date.now() / 1000 - ts)
  if (s < 60) return `${s.toFixed(0)} s`
  if (s < 3600) return `${(s / 60).toFixed(0)} min`
  return `${(s / 3600).toFixed(1)} h`
}

export function LinkBadge({ snapshot, status, stale }: { snapshot: Snapshot | null; status: StreamStatus; stale: boolean }) {
  if (status !== "open") {
    return (
      <Badge variant="destructive" className="gap-1">
        <CircleSlash className="h-3 w-3" /> dashboard ↔ bridge {status}
      </Badge>
    )
  }
  const st = snapshot?.connection.state
  if (st === "connected" && !stale) {
    return (
      <Badge className="gap-1 bg-emerald-600 hover:bg-emerald-600">
        <CheckCircle2 className="h-3 w-3" /> live
      </Badge>
    )
  }
  if (st === "connected") {
    return (
      <Badge className="gap-1 bg-amber-500 hover:bg-amber-500">
        <AlertTriangle className="h-3 w-3" /> stale
      </Badge>
    )
  }
  return (
    <Badge variant="destructive" className="gap-1">
      {st === "connecting" ? <Loader2 className="h-3 w-3 animate-spin" /> : <CircleSlash className="h-3 w-3" />}
      controller {st ?? "unknown"}
    </Badge>
  )
}

export function ConnectionPanel({ snapshot, status }: { snapshot: Snapshot | null; status: StreamStatus }) {
  const c = snapshot?.connection
  const dev = snapshot?.device ?? {}
  const rows: [string, React.ReactNode][] = [
    ["Endpoint", <code key="e" className="text-xs">{c?.endpoint ?? "—"}</code>],
    ["Controller link", c?.state ?? "—"],
    ["Connected for", since(c?.connected_since ?? null)],
    ["Last sign of life", c?.alive_age_s != null ? `${c.alive_age_s.toFixed(1)} s ago` : "—"],
    ["Sessions / attempts", c ? `${c.sessions} / ${c.attempts}` : "—"],
    ["Manufacturer", dev.manufacturer?.value ?? "—"],
    ["Model", dev.model?.value ?? "—"],
    ["User level", dev.user_level?.value ?? "—"],
  ]
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="flex items-center gap-2 text-base">
          Controller <Lock className="h-4 w-4 text-muted-foreground" />
          <span className="text-xs font-normal text-muted-foreground">read-only</span>
        </CardTitle>
        <CardDescription>OPC UA session held by the bridge (one session, subscription-based).</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        {status !== "open" && (
          <p className="rounded-md bg-red-500/10 p-2 text-red-600">
            The dashboard cannot reach the bridge. Is <code>krc-twin serve</code> (or <code>demo</code>) running?
          </p>
        )}
        {c?.last_error && (
          <p className="rounded-md bg-amber-500/10 p-2 text-amber-700 dark:text-amber-400">
            {c.last_error}
            {c.next_retry_in_s != null && <> — retrying in {c.next_retry_in_s.toFixed(1)} s</>}
          </p>
        )}
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1">
          {rows.map(([k, v]) => (
            <div key={k} className="contents">
              <dt className="text-muted-foreground">{k}</dt>
              <dd className="truncate">{v}</dd>
            </div>
          ))}
        </dl>
        {c && Object.keys(c.namespaces).length > 0 && (
          <div className="text-xs text-muted-foreground">
            Namespaces:{" "}
            {Object.entries(c.namespaces).map(([k, n]) => (
              <span key={k} className="mr-2">
                {k}=ns{n.index} <span className="opacity-70">({n.resolved_by})</span>
              </span>
            ))}
          </div>
        )}
        {Array.isArray(dev.components) && dev.components.length > 0 && (
          <div className="flex flex-wrap gap-1">
            {dev.components.map((x: string) => (
              <Badge key={x} variant="outline" className="font-normal">
                {x}
              </Badge>
            ))}
          </div>
        )}
      </CardContent>
    </Card>
  )
}

export function JointTable({ snapshot, stale }: { snapshot: Snapshot | null; stale: boolean }) {
  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base">Axes</CardTitle>
        <CardDescription>
          Controller values with their OPC UA status. Bars show position within the profile's limits.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <table className={`w-full text-sm ${stale ? "opacity-60" : ""}`}>
          <thead className="text-left text-xs text-muted-foreground">
            <tr>
              <th className="py-1 pr-2">Axis</th>
              <th className="py-1 pr-2 text-right">Position °</th>
              <th className="py-1 pr-2 w-[35%]">Range</th>
              <th className="py-1 pr-2 text-right">Motor °C</th>
              <th className="py-1">Status</th>
            </tr>
          </thead>
          <tbody>
            {(snapshot?.joints ?? []).map((j) => {
              const v = j.position_deg.good ? (j.position_deg.value as number) : null
              const [lo, hi] = j.limits_deg
              const pct = v === null ? null : Math.min(100, Math.max(0, ((v - lo) / (hi - lo)) * 100))
              const temp = j.motor_temperature_c
              return (
                <tr key={j.name} className="border-t border-border">
                  <td className="py-1.5 pr-2 font-medium">{j.name}</td>
                  <td className="py-1.5 pr-2 text-right tabular-nums">{fmt(v)}</td>
                  <td className="py-1.5 pr-2">
                    <div className="relative h-2 rounded bg-muted" title={`${lo}° … ${hi}°`}>
                      {pct !== null && (
                        <div
                          className={`absolute top-0 h-2 w-1.5 -translate-x-1/2 rounded ${j.within_limits ? "bg-orange-500" : "bg-red-600"}`}
                          style={{ left: `${pct}%` }}
                        />
                      )}
                    </div>
                  </td>
                  <td className="py-1.5 pr-2 text-right tabular-nums">
                    {temp ? (temp.good ? fmt(temp.value, 1) : <span className="text-red-600">{temp.status}</span>) : "—"}
                  </td>
                  <td className="py-1.5">
                    {j.position_deg.good ? (
                      <span className="text-xs text-emerald-600">Good{j.unit_from === "default" ? " (unit assumed)" : ""}</span>
                    ) : (
                      <span className="text-xs text-red-600">{j.position_deg.status}</span>
                    )}
                  </td>
                </tr>
              )
            })}
          </tbody>
        </table>
        {!snapshot && <p className="py-4 text-center text-sm text-muted-foreground">Waiting for the bridge…</p>}
      </CardContent>
    </Card>
  )
}
