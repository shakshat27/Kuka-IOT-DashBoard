"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { Circle, Download, Pause, Play, Square, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import { Input } from "@/components/ui/input"
import { Slider } from "@/components/ui/slider"
import { api, downloadTwinCsv, type Frame, type Snapshot } from "@/lib/twin"

type Meta = { id: string; name: string; started_at: number; stopped_at: number | null; frames: number; incomplete_frames: number; stop_reason?: string }
type Recording = { meta: Meta; frames: Frame[]; stats: Record<string, any>; decimation: number }

/** Record real motion, list recordings, and scrub one back as a ghost over the live twin. */
export function RecordingsPanel({
  snapshot,
  canRecord,
  onReplayPose,
}: {
  snapshot: Snapshot | null
  canRecord: boolean
  onReplayPose: (qDeg: (number | null)[] | null) => void
}) {
  const [name, setName] = useState("")
  const [list, setList] = useState<Meta[]>([])
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [rec, setRec] = useState<Recording | null>(null)
  const [idx, setIdx] = useState(0)
  const [playing, setPlaying] = useState(false)
  const active = snapshot?.recording ?? null
  const playRef = useRef<number | null>(null)

  const refresh = useCallback(async () => {
    try {
      const r = await api<{ recordings: Meta[] }>("/api/recordings")
      setList(r.recordings)
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e))
    }
  }, [])

  useEffect(() => {
    refresh()
    const t = setInterval(refresh, 5000)
    return () => clearInterval(t)
  }, [refresh])

  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true)
    setError(null)
    try {
      await fn()
      await refresh()
    } catch (e) {
      setError(String(e instanceof Error ? e.message : e))
    } finally {
      setBusy(false)
    }
  }

  const open = (id: string) =>
    act(async () => {
      const r = await api<Recording>(`/api/recordings/${encodeURIComponent(id)}`)
      setRec(r)
      setIdx(0)
      setPlaying(false)
    })

  // replay: pose the ghost from the selected frame
  useEffect(() => {
    if (!rec || !rec.frames.length) {
      onReplayPose(null)
      return
    }
    const f = rec.frames[Math.min(idx, rec.frames.length - 1)]
    onReplayPose(f.stale ? null : f.q_deg)
  }, [rec, idx, onReplayPose])

  // real-time playback using recorded timestamps
  useEffect(() => {
    if (!playing || !rec) return
    const frames = rec.frames
    const t0 = performance.now()
    const start = idx
    const base = frames[start]?.t ?? 0
    const tick = () => {
      const target = base + (performance.now() - t0) / 1000
      let i = start
      while (i < frames.length - 1 && frames[i + 1].t <= target) i++
      setIdx(i)
      if (i >= frames.length - 1) {
        setPlaying(false)
        return
      }
      playRef.current = requestAnimationFrame(tick)
    }
    playRef.current = requestAnimationFrame(tick)
    return () => {
      if (playRef.current) cancelAnimationFrame(playRef.current)
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [playing, rec])

  const close = () => {
    setPlaying(false)
    setRec(null)
  }

  const cur = rec?.frames[idx]
  const elapsed = cur && rec ? cur.t - rec.frames[0].t : 0

  return (
    <Card>
      <CardHeader className="pb-3">
        <CardTitle className="text-base">Record &amp; replay</CardTitle>
        <CardDescription>
          Captures real motion at the stream rate. Export gives complete frames in the twin's radians, ready for a simulator.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-sm">
        <div className="flex gap-2">
          {active ? (
            <Button variant="destructive" disabled={busy} onClick={() => act(() => api("/api/recordings/stop", { method: "POST" }))}>
              <Square className="mr-1 h-4 w-4" /> Stop ({active.elapsed_s.toFixed(0)} s, {active.frames} frames)
            </Button>
          ) : (
            <>
              <Input placeholder="name, e.g. pallet cycle 3" value={name} maxLength={80} onChange={(e) => setName(e.target.value)} />
              <Button
                disabled={busy || !canRecord}
                title={canRecord ? "" : "Recording needs a live, non-stale controller link"}
                onClick={() => act(() => api("/api/recordings", { method: "POST", body: JSON.stringify({ name }) }))}
              >
                <Circle className="mr-1 h-4 w-4 fill-red-500 text-red-500" /> Record
              </Button>
            </>
          )}
        </div>
        {active && active.incomplete_frames > 0 && (
          <p className="text-xs text-amber-600">{active.incomplete_frames} frame(s) so far were stale or had a Bad axis; they are kept but flagged.</p>
        )}
        {error && <p className="text-xs text-red-600">{error}</p>}

        {rec && (
          <div className="space-y-2 rounded-md border p-3">
            <div className="flex items-center justify-between">
              <div className="font-medium">{rec.meta.name || rec.meta.id}</div>
              <Button size="icon" variant="ghost" onClick={close} aria-label="Close replay">
                <X className="h-4 w-4" />
              </Button>
            </div>
            <div className="flex items-center gap-2">
              <Button size="icon" variant="outline" onClick={() => setPlaying((p) => !p)} aria-label={playing ? "Pause" : "Play"}>
                {playing ? <Pause className="h-4 w-4" /> : <Play className="h-4 w-4" />}
              </Button>
              <Slider
                value={[idx]}
                min={0}
                max={Math.max(0, rec.frames.length - 1)}
                step={1}
                onValueChange={([v]) => {
                  setPlaying(false)
                  setIdx(v)
                }}
              />
              <span className="w-16 text-right tabular-nums text-xs">{elapsed.toFixed(1)} s</span>
            </div>
            <p className="text-xs text-muted-foreground">
              Blue ghost = recorded pose. {rec.stats.complete} of {rec.stats.frames} frames complete
              {rec.decimation > 1 && <> (showing every {rec.decimation}th)</>}.
              {cur?.stale && <span className="text-amber-600"> This frame was stale.</span>}
            </p>
          </div>
        )}

        <div className="max-h-56 space-y-1 overflow-y-auto">
          {list.length === 0 && <p className="text-xs text-muted-foreground">No recordings yet.</p>}
          {list.map((m) => (
            <div key={m.id} className="flex items-center justify-between gap-2 rounded px-2 py-1 hover:bg-muted">
              <button className="min-w-0 flex-1 truncate text-left" onClick={() => open(m.id)} disabled={!m.stopped_at}>
                <span className="font-medium">{m.name || "untitled"}</span>{" "}
                <span className="text-xs text-muted-foreground">
                  {new Date(m.started_at * 1000).toLocaleString()} · {m.stopped_at ? `${m.frames} frames` : "recording…"}
                  {m.incomplete_frames > 0 && ` · ${m.incomplete_frames} flagged`}
                  {m.stop_reason && m.stop_reason !== "stopped by user" && <span className="text-amber-600"> · {m.stop_reason}</span>}
                </span>
              </button>
              {m.stopped_at && (
                <Button size="icon" variant="ghost" aria-label="Download twin CSV" onClick={() => act(() => downloadTwinCsv(m.id))}>
                  <Download className="h-4 w-4" />
                </Button>
              )}
            </div>
          ))}
        </div>
      </CardContent>
    </Card>
  )
}
