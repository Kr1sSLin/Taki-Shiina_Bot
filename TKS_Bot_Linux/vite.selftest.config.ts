import { builtinModules } from 'node:module'
import { resolve } from 'node:path'
import { defineConfig } from 'vite'
import { externalizeDepsPlugin } from 'electron-vite'

const nodeBuiltins = builtinModules.flatMap((mod) => [mod, `node:${mod}`])

export default defineConfig({
  plugins: [externalizeDepsPlugin()],
  resolve: {
    alias: {
      '@shared': resolve('src/shared'),
      '@main': resolve('src/main')
    },
    conditions: ['node'],
    mainFields: ['module', 'jsnext:main', 'jsnext']
  },
  build: {
    outDir: resolve('out/selftest'),
    emptyOutDir: true,
    ssr: resolve('src/selftest/index.ts'),
    target: 'node20',
    minify: false,
    reportCompressedSize: false,
    rollupOptions: {
      external: ['electron', /^electron\/.+/, ...nodeBuiltins],
      output: {
        format: 'cjs',
        entryFileNames: 'index.js',
        inlineDynamicImports: true
      }
    }
  }
})
