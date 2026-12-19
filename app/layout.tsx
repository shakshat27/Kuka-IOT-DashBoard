import type { Metadata } from "next"
import "./globals.css"

export const metadata: Metadata = {
  title: "krc-twin",
  description: "Read-only real2sim digital twin for KUKA KRC controllers",
}

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  )
}
