import type { Metadata } from "next"
import { WearReplay } from "@/components/twin/wear-replay"

export const metadata: Metadata = { title: "Wear replay · krc-twin" }

export default function WearPage() {
  return (
    <main className="min-h-screen bg-background">
      <WearReplay />
    </main>
  )
}
