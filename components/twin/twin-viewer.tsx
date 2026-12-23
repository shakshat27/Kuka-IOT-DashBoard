"use client"

import { useEffect, useRef } from "react"
import * as THREE from "three"
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js"
import type { RobotProfile } from "@/lib/twin"

type Arm = { root: THREE.Group; joints: THREE.Group[]; materials: THREE.MeshStandardMaterial[] }

const LIVE = 0xf97316
const STALE = 0x71717a
const GHOST = 0x38bdf8

function linkBetween(from: THREE.Vector3, to: THREE.Vector3, radius: number, mat: THREE.Material): THREE.Mesh | null {
  const dir = new THREE.Vector3().subVectors(to, from)
  const len = dir.length()
  if (len < 1e-4) return null
  const mesh = new THREE.Mesh(new THREE.CylinderGeometry(radius, radius, len, 20), mat)
  mesh.position.copy(from).addScaledVector(dir, 0.5)
  mesh.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), dir.normalize())
  return mesh
}

/** Rough size of the arm (sum of link offsets) relative to a ~0.9 m robot, for drawing thickness and camera. */
function robotScale(profile: RobotProfile): number {
  const len = [...profile.joints.map((j) => j.origin), profile.flange].reduce((a, o) => a + Math.hypot(...o), 0)
  return Math.max(0.6, Math.min(3, len / 1.0))
}

/** Build the kinematic chain straight from the profile, so the twin always matches the server's FK. */
function buildArm(profile: RobotProfile, color: number, opacity = 1): Arm {
  const materials: THREE.MeshStandardMaterial[] = []
  const mat = (c: number) => {
    const m = new THREE.MeshStandardMaterial({ color: c, roughness: 0.55, metalness: 0.15, transparent: opacity < 1, opacity })
    materials.push(m)
    return m
  }
  const linkMat = mat(color)
  const jointMat = mat(0x27272a)
  const root = new THREE.Group()
  const base = new THREE.Mesh(new THREE.CylinderGeometry(0.09, 0.11, 0.06, 32), jointMat)
  base.rotation.x = Math.PI / 2
  base.position.z = 0.03
  root.add(base)

  const joints: THREE.Group[] = []
  let parent: THREE.Object3D = root
  const scale = robotScale(profile)
  profile.joints.forEach((j, i) => {
    const mount = new THREE.Group()
    mount.position.set(...j.origin)
    parent.add(mount)
    const rot = new THREE.Group()
    rot.userData.axis = new THREE.Vector3(...j.axis).normalize()
    mount.add(rot)
    joints.push(rot)

    const hub = new THREE.Mesh(new THREE.CylinderGeometry(0.045 * scale, 0.045 * scale, 0.07 * scale, 24), jointMat)
    hub.quaternion.setFromUnitVectors(new THREE.Vector3(0, 1, 0), rot.userData.axis)
    rot.add(hub)

    const next = i + 1 < profile.joints.length ? profile.joints[i + 1].origin : profile.flange
    const link = linkBetween(new THREE.Vector3(), new THREE.Vector3(...next), (i < 3 ? 0.035 : 0.025) * scale, linkMat)
    if (link) rot.add(link)
    if (i === 0) {
      // base column from the floor up to A1 (tall on a KR 16, zero-height on a KR 6)
      const column = linkBetween(new THREE.Vector3(0, 0, 0.06), new THREE.Vector3(...j.origin), 0.06 * scale, linkMat)
      if (column) root.add(column)
    }
    parent = rot
  })
  const flange = new THREE.Mesh(new THREE.CylinderGeometry(0.03, 0.03, 0.012, 24), jointMat)
  flange.position.set(...profile.flange)
  flange.rotation.z = Math.PI / 2
  parent.add(flange)
  return { root, joints, materials }
}

function pose(arm: Arm, q: (number | null)[] | null) {
  if (!q) return
  arm.joints.forEach((g, i) => {
    const a = q[i]
    if (a === null || a === undefined || !Number.isFinite(a)) return // hold last pose for a bad axis
    g.quaternion.setFromAxisAngle(g.userData.axis, a)
  })
}

export function TwinViewer({
  profile,
  q,
  ghostQ,
  live: isLive,
}: {
  profile: RobotProfile
  q: (number | null)[] | null
  ghostQ?: (number | null)[] | null
  live: boolean
}) {
  const host = useRef<HTMLDivElement>(null)
  const live = useRef<Arm | null>(null)
  const ghost = useRef<Arm | null>(null)
  const frame = useRef<() => void>(() => {})

  useEffect(() => {
    const el = host.current
    if (!el) return
    const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true })
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2))
    el.appendChild(renderer.domElement)

    const scene = new THREE.Scene()
    const camera = new THREE.PerspectiveCamera(40, 1, 0.01, 50)
    camera.up.set(0, 0, 1) // the robot (and OPC UA world) is Z-up
    const sc = robotScale(profile)
    camera.position.set(1.6 * sc, -1.4 * sc, 1.2 * sc)
    const controls = new OrbitControls(camera, renderer.domElement)
    controls.target.set(0.2 * sc, 0, 0.5 * sc)
    controls.enableDamping = true

    scene.add(new THREE.HemisphereLight(0xffffff, 0x444444, 1.6))
    const sun = new THREE.DirectionalLight(0xffffff, 1.8)
    sun.position.set(2, -2, 3)
    scene.add(sun)
    const grid = new THREE.GridHelper(2 * Math.ceil(sc), 8 * Math.ceil(sc), 0x888888, 0x444444)
    grid.rotation.x = Math.PI / 2
    scene.add(grid)
    scene.add(new THREE.AxesHelper(0.2))

    live.current = buildArm(profile, LIVE)
    ghost.current = buildArm(profile, GHOST, 0.35)
    ghost.current.root.visible = false
    scene.add(live.current.root, ghost.current.root)
    pose(live.current, profile.joints.map((j, i) => (j.sign * (profile.home_deg[i] + j.offset_deg) * Math.PI) / 180))

    const resize = () => {
      const w = el.clientWidth || 1
      const h = el.clientHeight || 1
      renderer.setSize(w, h, false)
      renderer.domElement.style.width = "100%"
      renderer.domElement.style.height = "100%"
      camera.aspect = w / h
      camera.updateProjectionMatrix()
    }
    const ro = new ResizeObserver(resize)
    ro.observe(el)
    resize()

    let raf = 0
    const loop = () => {
      controls.update()
      renderer.render(scene, camera)
      raf = requestAnimationFrame(loop)
    }
    loop()
    frame.current = () => renderer.render(scene, camera)

    return () => {
      cancelAnimationFrame(raf)
      ro.disconnect()
      controls.dispose()
      scene.traverse((o) => {
        if (o instanceof THREE.Mesh) o.geometry.dispose()
      })
      live.current?.materials.forEach((m) => m.dispose())
      ghost.current?.materials.forEach((m) => m.dispose())
      renderer.dispose()
      el.removeChild(renderer.domElement)
    }
  }, [profile])

  useEffect(() => {
    if (!live.current) return
    pose(live.current, q)
    live.current.materials[0].color.setHex(isLive ? LIVE : STALE)
  }, [q, isLive, profile])

  useEffect(() => {
    if (!ghost.current) return
    ghost.current.root.visible = !!ghostQ
    pose(ghost.current, ghostQ ?? null)
  }, [ghostQ])

  return <div ref={host} className="h-full w-full min-h-[360px]" aria-label="3D digital twin of the robot" />
}
