"use client"

import Link from "next/link"
import dynamic from "next/dynamic"
import { useCallback, useEffect, useMemo, useState } from "react"
import { Activity, AlertTriangle, Box, Lock } from "lucide-react"
import { Badge } from "@/components/ui/badge"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { api, toTwinRad, useTwinStream, type RobotProfile, type Snapshot } from "@/lib/twin"
import { ConnectionPanel, JointTable, LinkBadge } from "./panels"
import { LiveChart } from "./live-chart"
import { RecordingsPanel } from "./recordings-panel"
import { HealthPanel } from "./health-panel"

const TwinViewer = dynamic(() => import("./twin-viewer").then((m) => m.TwinViewer), { ssr: false })

export function TwinDashboard() {
  const { snapshot, status, history, pose, stale, silent } = useTwinStream()
  const [profile, setProfile] = useState<RobotProfile | null>(null)
  const [profileError, setProfileError] = useState<string | null>(null)
  const [replayDeg, setReplayDeg] = useState<(number | null)[] | null>(null)

  useEffect(() => {
    if (profile || status !== "open") return
    api<RobotProfile>("/api/profile").then((p) => (setProfile(p), setProfileError(null)), (e) => setProfileError(String(e?.message ?? e)))
  }, [profile, status])

  const ghostQ = useMemo(
    () => (profile && replayDeg ? replayDeg.map((d, i) => (d === null ? null : toTwinRad(profile.joints[i], d))) : null),
    [profile, replayDeg],
  )
  const onReplayPose = useCallback((d: (number | null)[] | null) => setReplayDeg(d), [])
  const joints = snapshot?.joints.map((j) => j.name) ?? profile?.joints.map((j) => j.name) ?? []
  const canRecord = !!snapshot && !stale && snapshot.connection.state === "connected"
  const badAxes = snapshot?.joints.filter((j) => !j.position_deg.good).length ?? 0
  const neverSeen = snapshot ? snapshot.joints.filter((_, i) => pose?.[i] == null).map((j) => j.name) : null
  const poseLive = !stale && badAxes === 0
  const outOfLimits = snapshot?.joints.filter((j) => j.within_limits === false).map((j) => j.name) ?? []

  return (
    <div className="flex min-h-screen flex-col">
      <header className="sticky top-0 z-10 flex h-14 items-center gap-3 border-b bg-background/95 px-4 backdrop-blur md:px-6">
        <span className="text-lg font-bold text-orange-600">krc-twin</span>
        <span className="hidden text-sm text-muted-foreground sm:inline">real2sim digital twin for KUKA KRC controllers</span>
        <div className="ml-auto flex items-center gap-2">
          <Link href="/wear" className="text-sm underline-offset-4 hover:underline">Wear replay</Link>
          <Badge variant="outline" className="gap-1">
            <Lock className="h-3 w-3" /> read-only
          </Badge>
          <HealthBadge snapshot={snapshot} stale={stale} />
          <LinkBadge snapshot={snapshot} status={status} stale={stale} />
        </div>
      </header>

      <main className="container mx-auto flex-1 space-y-4 p-4 md:p-6">
        {profile && !profile.verified && (
          <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-3 text-sm">
            <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
            <div>
              <b>Twin geometry not verified for {profile.name}.</b> {profile.note}
            </div>
          </div>
        )}
        {(badAxes > 0 || outOfLimits.length > 0) && (
          <div className="rounded-md border border-red-500/40 bg-red-500/10 p-3 text-sm text-red-700 dark:text-red-400">
            {badAxes > 0 && <div>{badAxes} axis value(s) are not Good: the twin is not showing the robot&apos;s present pose.</div>}
            {outOfLimits.length > 0 && <div>Outside profile limits: {outOfLimits.join(", ")} — check calibration or profile.</div>}
          </div>
        )}

        <Tabs defaultValue="twin">
          <TabsList>
            <TabsTrigger value="twin" className="gap-1">
              <Box className="h-4 w-4" /> Twin
            </TabsTrigger>
            <TabsTrigger value="health" className="gap-1">
              <Activity className="h-4 w-4" /> Health
            </TabsTrigger>
          </TabsList>
          <TabsContent value="health" className="mt-4">
            <HealthPanel joints={joints} stale={stale} />
          </TabsContent>
          <TabsContent value="twin" className="mt-4 space-y-4">
        <div className="grid gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
          <Card className="overflow-hidden">
            <CardHeader className="flex flex-row items-center justify-between pb-2">
              <CardTitle className="text-base">Digital twin {profile && <span className="font-normal text-muted-foreground">· {profile.name}</span>}</CardTitle>
              <span className="text-xs text-muted-foreground">{poseLive ? "orange = live" : "grey = not live, last good pose"}{replayDeg ? " · blue = replay" : ""}</span>
            </CardHeader>
            <CardContent className="relative h-[460px] p-0">
              {profile ? (
                <>
                  <TwinViewer profile={profile} q={pose} ghostQ={ghostQ} live={poseLive} />
                  {(!neverSeen || neverSeen.length > 0) && (
                    <p className="absolute inset-x-4 top-2 rounded-md border bg-background/90 p-2 text-center text-xs">
                      No position received yet{neverSeen && neverSeen.length < joints.length ? ` for ${neverSeen.join(", ")}` : ""}: drawn in
                      the profile&apos;s home pose, not the robot&apos;s.
                    </p>
                  )}
                </>
              ) : (
                <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
                  {profileError ? `Could not load robot profile: ${profileError}` : "Loading robot profile…"}
                </div>
              )}
            </CardContent>
          </Card>
          <div className="space-y-4">
            <ConnectionPanel snapshot={snapshot} status={status} receiving={status === "open" && !silent} />
            <JointTable snapshot={snapshot} stale={stale} />
          </div>
        </div>

        <div className="grid gap-4 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
          <LiveChart history={history} joints={joints} stale={stale} />
          <RecordingsPanel snapshot={snapshot} canRecord={canRecord} onReplayPose={onReplayPose} />
        </div>
          </TabsContent>
        </Tabs>
      </main>

      <footer className="border-t py-2 text-center text-xs text-muted-foreground">
        krc-twin v0.2 · reads the controller over OPC UA, never writes to it
      </footer>
    </div>
  )
}

function HealthBadge({ snapshot, stale }: { snapshot: Snapshot | null; stale: boolean }) {
  const c = snapshot?.condition
  if (!c) return null
  const levels = Object.entries(c.levels)
  const alarm = levels.filter(([, l]) => l === "alarm").map(([k]) => k)
  const watch = levels.filter(([, l]) => l === "watch").map(([k]) => k)
  if (alarm.length) return <Badge className="gap-1 bg-red-600 hover:bg-red-600">ALARM {alarm.join(", ")}{stale ? " (last known)" : ""}</Badge>
  if (watch.length) return <Badge className="gap-1 bg-amber-500 hover:bg-amber-500">WATCH {watch.join(", ")}{stale ? " (last known)" : ""}</Badge>
  if (c.learning)
    return (
      <Badge variant="outline" className="gap-1">
        <Activity className="h-3 w-3" /> learning {c.baseline_done}/{c.baseline_needed}{stale ? " (paused)" : ""}
      </Badge>
    )
  const unjudged = levels.filter(([, l]) => l !== "ok").map(([k]) => k)
  if (stale || unjudged.length)
    return (
      <Badge variant="outline" className="gap-1" title={stale ? "no live data" : `not or only partly judged: ${unjudged.join(", ")}`}>
        {stale ? "health unknown" : `health not fully judged: ${unjudged.join(", ")}`}
      </Badge>
    )
  return <Badge className="gap-1 bg-emerald-600 hover:bg-emerald-600">healthy</Badge>
}
