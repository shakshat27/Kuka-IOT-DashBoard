/** @type {import('next').NextConfig} */
const nextConfig = {
  // Type errors fail the build: a dashboard that lies about types will lie about data.
  typescript: { ignoreBuildErrors: false },
  eslint: { ignoreDuringBuilds: true },
  images: { unoptimized: true },
}

export default nextConfig
