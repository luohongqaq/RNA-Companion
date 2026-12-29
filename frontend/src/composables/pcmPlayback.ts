// 每次播放拥有独立的时钟。暂停时冻结时钟，切换消息时关闭所有已排期的片段。
export class PcmPlayback {
  private context = new AudioContext()
  private gain = this.context.createGain()
  private nextStart = 0
  private pending = 0
  private complete = false
  private stopped = false

  constructor(volume: number, private ended: () => void) {
    this.volume = volume
    this.gain.connect(this.context.destination)
  }

  set volume(value: number) { this.gain.gain.value = value }
  pause() { return this.context.suspend() }
  resume() { return this.context.resume() }
  stop() {
    this.stopped = true
    void this.context.close()
  }

  async play(data: ReadableStream<Uint8Array>, rate: number, started: () => void) {
    const reader = data.getReader()
    let tail: number | undefined
    try {
      await this.resume()
      while (!this.stopped) {
        const { value, done } = await reader.read()
        if (done || this.stopped) break
        if (!value.length) continue
        // 网络分块可能恰好切在一个 16 位采样的两个字节之间。
        let bytes = value
        if (tail !== undefined) {
          bytes = new Uint8Array(value.length + 1)
          bytes[0] = tail
          bytes.set(value, 1)
        }
        tail = bytes.length % 2 ? bytes[bytes.length - 1] : undefined
        const frames = Math.floor(bytes.length / 2)
        if (!frames) continue
        const buffer = this.context.createBuffer(1, frames, rate)
        const samples = buffer.getChannelData(0)
        const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.length)
        for (let i = 0; i < frames; i++) samples[i] = view.getInt16(i * 2, true) / 32768
        const first = !this.nextStart
        this.schedule(buffer)
        if (first) started()
      }
      if (this.stopped) return
      if (tail !== undefined || !this.nextStart) throw new Error('语音数据不完整')
      this.complete = true
      if (!this.pending) this.ended()
    } finally {
      reader.releaseLock()
    }
  }

  private schedule(buffer: AudioBuffer) {
    const source = this.context.createBufferSource()
    source.buffer = buffer
    source.connect(this.gain)
    this.pending++
    source.onended = () => {
      this.pending--
      if (!this.stopped && this.complete && !this.pending) this.ended()
    }
    // 首片和缓冲耗尽时留 100 毫秒余量，正常衔接按采样时长连续排期。
    const now = this.context.currentTime
    if (this.nextStart <= now) this.nextStart = now + 0.1
    source.start(this.nextStart)
    this.nextStart += buffer.duration
  }
}
