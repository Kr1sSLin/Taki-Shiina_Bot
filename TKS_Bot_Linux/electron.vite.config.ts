import { resolve } from 'node:path'
import { defineConfig, externalizeDepsPlugin } from 'electron-vite'
import react from '@vitejs/plugin-react'

export default defineConfig({
  main: {
    plugins: [externalizeDepsPlugin()],
    resolve: {
      alias: {
        '@shared': resolve('src/shared'),
        '@main': resolve('src/main')
      }
    },
    build: {
      rollupOptions: {
        input: {
          index: resolve('src/main/index.ts')
        },
        /**
         * ⚠️ 必须把 chunk 输出到与入口**同一目录**，不能用 electron-vite 默认的 `chunks/` 子目录。
         *
         * 原因：主进程代码用 `__dirname` 定位预加载脚本与渲染页面
         * （`join(__dirname, '../preload/index.js')`、`join(__dirname, '../renderer/index.html')`）。
         * 若 chunk 落在 `out/main/chunks/`，模块里的 `__dirname` 会变成 `out/main/chunks`，
         * 导致预加载脚本加载失败、渲染页面找不到。
         *
         * 让 chunk 与入口同层，`__dirname` 对二者一致，相对路径语义与单文件构建一致。
         */
        output: {
          entryFileNames: '[name].js',
          chunkFileNames: '[name]-[hash].js'
        }
      }
    }
  },
  preload: {
    plugins: [externalizeDepsPlugin()],
    resolve: {
      alias: {
        '@shared': resolve('src/shared')
      }
    },
    build: {
      rollupOptions: {
        input: { index: resolve('src/preload/index.ts') }
      }
    }
  },
  renderer: {
    root: resolve('src/renderer'),
    resolve: {
      alias: {
        '@shared': resolve('src/shared'),
        '@renderer': resolve('src/renderer/src')
      }
    },
    plugins: [react()],
    build: {
      rollupOptions: {
        input: { index: resolve('src/renderer/index.html') }
      }
    }
  }
})
