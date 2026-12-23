"use client"

import { useEffect, useRef, useState } from "react"

// ---------- types mirroring server/krc_twin snapshots ----------

export type Signal = {
  value: number | string | null
  good: boolean
  status: string
  source_ts: number | null
  received_at: number | null
}

export type JointState = {
  name: string
  position_deg: Signal
  twin_rad: number | null
  within_limits: boolean | null
  limits_deg: [number, number]
  unit_from: "server" | "default"
  motor_temperature_c: Signal | null
}

export type Snapshot = {
  seq: number
  t: number
  stale: boolean
  read_only: boolean
  connection: {
    state: string
    endpoint: string
    connected_since: number | null
    alive_age_s: number | null
    clock_offset_s: number | null
    server_state: string | null
    last_error: string | null
    last_error_kind: string | null
    attempts: number
    sessions: number
    next_retry_in_s: number | null
    namespaces: Record<string, { index: number; resolved_by: string; uri: string }>
  }
  device: Record<string, any>
  profile: { id: string; name: string; verified: boolean }
  joints: JointState[]
  condition?: { learning: boolean; baseline_done: number; baseline_needed: number; levels: Record<string, string> }
  recording: { id: string; frames: number; incomplete_frames: number; elapsed_s: number } | null
}

export type ProfileJoint = {
  name: string
  origin: [number, number, number]
  axis: [number, number, number]
  limits_deg: [number, number]
  sign: number
  offset_deg: number
}

export type RobotProfile = {
  id: string
  name: string
  verified: boolean
  note: string
  joints: ProfileJoint[]
  flange: [number, number, number]
  home_deg: number[]
}

export type Frame = { t: number; stale: boolean; q_deg: (number | null)[]; temp_c: (number | null)[] }

// ---------- endpoints ----------

function defaultApi(): string {
  if (typeof window === "undefined") return "http://127.0.0.1:8765"
  return `${window.location.protocol}//${window.location.hostname}:8765`
}

export const API_BASE = (process.env.NEXT_PUBLIC_TWIN_API || "").replace(/\/$/, "") || defaultApi()
// NOTE: a NEXT_PUBLIC_ token ends up in the browser bundle. It keeps casual clients off a shared
// network; it is not a substitute for network isolation of the robot cell.
const TOKEN = process.env.NEXT_PUBLIC_TWIN_TOKEN || ""

export function wsUrl(): string {
  const base = API_BASE.replace(/^http/, "ws")
  return `${base}/ws/state${TOKEN ? `?token=${encodeURIComponent(TOKEN)}` : ""}`
}

export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers)
  if (TOKEN) headers.set("Authorization", `Bearer ${TOKEN}`)
  if (init.body) headers.set("Content-Type", "application/json")
  const res = await fetch(`${API_BASE}${path}`, { ...init, headers, cache: "no-store" }).catch(() => {
    throw new Error(`Cannot reach the bridge at ${API_BASE}`)
  })
  if (!res.ok) {
    let detail = res.statusText
    try {
      detail = (await res.json()).detail ?? detail
    } catch {}
    throw new Error(`${res.status}: ${detail}`)
  }
  const type = res.headers.get("content-type") || ""
  return (type.includes("json") ? res.json() : res.text()) as Promise<T>
}

export async function downloadTwinCsv(id: string): Promise<void> {
  const text = await api<string>(`/api/recordings/${encodeURIComponent(id)}/twin.csv`)
  const url = URL.createObjectURL(new Blob([text], { type: "text/csv" }))
  const a = document.createElement("a")
  a.href = url
  a.download = `${id}-twin.csv`
  a.click()
  URL.revokeObjectURL(url)
}

// ---------- calibration (must match server/krc_twin/profile.py) ----------

export function toTwinRad(j: ProfileJoint, deg: number): number {
  return (j.sign * (deg + j.offset_deg) * Math.PI) / 180
}

// ---------- live stream hook ----------

export type StreamStatus = "connecting" | "open" | "closed"

export type HistoryPoint = { t: number; q: (number | null)[]; temp: (number | null)[]; stale: boolean }

const UI_HZ = 15            // React re-render rate; the socket may deliver faster
const CHART_EVERY = 5       // the chart redraws on every 5th UI tick: it is far costlier than the rest
const HISTORY_S = 120
const GAP_S = 1             // samples further apart than this are not joined by a line
const SILENCE_STALE_S = 2.5 // no message for this long => treat as stale in the UI

export function useTwinStream() {
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null)
  const [status, setStatus] = useState<StreamStatus>("connecting")
  const [history, setHistory] = useState<HistoryPoint[]>([])
  const [silent, setSilent] = useState(false)
  const [pose, setPose] = useState<(number | null)[] | null>(null)
  const latest = useRef<Snapshot | null>(null)
  const held = useRef<(number | null)[]>([]) // last Good twin angle per axis; null = never received one
  const buf = useRef<HistoryPoint[]>([])
  const lastMsg = useRef(0)

  useEffect(() => {
    let ws: WebSocket | null = null
    let retry = 500
    let timer: ReturnType<typeof setTimeout> | null = null
    let closed = false

    const connect = () => {
      setStatus("connecting")
      ws = new WebSocket(wsUrl())
      ws.onopen = () => {
        retry = 500
        setStatus("open")
      }
      ws.onmessage = (ev) => {
        try {
          const s: Snapshot = JSON.parse(ev.data)
          latest.current = s
          lastMsg.current = performance.now()
          const p: HistoryPoint = {
            t: s.t,
            stale: s.stale,
            q: s.joints.map((j) => (j.position_deg.good ? (j.position_deg.value as number) : null)),
            temp: s.joints.map((j) => (j.motor_temperature_c?.good ? (j.motor_temperature_c.value as number) : null)),
          }
          held.current = s.joints.map((j, i) => j.twin_rad ?? held.current[i] ?? null)
          const prev = buf.current[buf.current.length - 1]
          if (prev && p.t < prev.t) buf.current = [] // the bridge's clock was set back
          else if (prev && p.t - prev.t > GAP_S)
            buf.current.push({ t: prev.t + 0.001, stale: true, q: p.q.map(() => null), temp: p.temp.map(() => null) })
          buf.current.push(p)
          const cutoff = s.t - HISTORY_S
          while (buf.current.length && buf.current[0].t < cutoff) buf.current.shift()
        } catch {
          // malformed frame: ignore, the next one will do
        }
      }
      ws.onclose = () => {
        setStatus("closed")
        if (closed) return
        timer = setTimeout(connect, retry)
        retry = Math.min(retry * 2, 5000)
      }
      ws.onerror = () => ws?.close()
    }
    connect()

    let tick = 0
    const ui = setInterval(() => {
      if (latest.current) {
        setSnapshot(latest.current)
        setPose(held.current)
      }
      if (tick++ % CHART_EVERY === 0) setHistory(buf.current.slice())
      setSilent(lastMsg.current > 0 && (performance.now() - lastMsg.current) / 1000 > SILENCE_STALE_S)
    }, 1000 / UI_HZ)

    return () => {
      closed = true
      if (timer) clearTimeout(timer)
      clearInterval(ui)
      ws?.close()
    }
  }, [])

  // The dashboard trusts nothing it cannot see refreshing: silence counts as stale.
  const stale = !snapshot || snapshot.stale || silent || status !== "open"
  return { snapshot, status, history, pose, stale, silent }
}
