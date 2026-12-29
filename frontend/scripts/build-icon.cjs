// 使用随项目安装的 Electron 生成 Windows 图标，避免打包时额外下载图片转换工具。
const { app, nativeImage } = require('electron')
const fs = require('node:fs')
const path = require('node:path')

const source = nativeImage.createFromPath(path.resolve('assets/icon/icon.png'))
if (source.isEmpty()) throw new Error('无法读取桌面图标')

// ICO 文件由目录和多张独立 PNG 组成。目录中的尺寸用一个字节表示，0 代表 256。
const sizes = [16, 24, 32, 48, 64, 128, 256]
const directory = Buffer.alloc(6 + sizes.length * 16)
directory.writeUInt16LE(1, 2)
directory.writeUInt16LE(sizes.length, 4)
let offset = directory.length
const images = sizes.map((size, index) => {
  const png = source.resize({ width: size, height: size, quality: 'best' }).toPNG()
  const entry = 6 + index * 16
  directory[entry] = directory[entry + 1] = size === 256 ? 0 : size
  directory.writeUInt16LE(1, entry + 4)
  directory.writeUInt16LE(32, entry + 6)
  directory.writeUInt32LE(png.length, entry + 8)
  directory.writeUInt32LE(offset, entry + 12)
  offset += png.length
  return png
})
fs.mkdirSync('release-build', { recursive: true })
fs.writeFileSync('release-build/companion.ico', Buffer.concat([directory, ...images]))
app.exit(0)
