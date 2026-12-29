import type { Provider } from '../contracts/tts'

type Option = { name:string; label:string; initial:number | string | boolean }
export const advanced:Record<Provider,Option[]> = {
  gpt_sovits: [
    { name:'text_split_method', label:'切句策略', initial:'cut5' },
    { name:'audio_format', label:'音频格式', initial:'wav' },
    { name:'top_k', label:'候选数 Top K', initial:15 },
    { name:'top_p', label:'采样概率 Top P', initial:1 },
    { name:'temperature', label:'采样温度', initial:1 },
    { name:'fragment_interval', label:'片段间隔（秒）', initial:0.3 },
    { name:'seed', label:'随机种子', initial:-1 },
  ],
  style_bert_vits2: [
    { name:'style_weight', label:'风格强度', initial:1 },
    { name:'sdp_ratio', label:'SDP 比例', initial:0.2 },
    { name:'noise', label:'噪声强度', initial:0.6 },
    { name:'noisew', label:'时长噪声', initial:0.8 },
    { name:'auto_split', label:'自动分句', initial:true },
    { name:'split_interval', label:'分句间隔（秒）', initial:0.5 },
    { name:'reference_audio_path', label:'参考音频路径', initial:'' },
  ],
  qwen_cloud: [{ name:'optimize_instructions', label:'自动优化朗读指令', initial:true }],
  stub: [],
}

const mappings = { gpt_sovits:'emotion_refs', style_bert_vits2:'emotion_styles', qwen_cloud:'emotion_instructions', stub:'' }
export type Emotion = { name:string; value:string; path:string; language:string }

export function readEmotions(provider:Provider, config:Record<string,unknown>):Emotion[] {
  return Object.entries(config[mappings[provider]] ?? {}).map(([name, value]) => {
    if (typeof value === 'string') return { name, value, path:'', language:'' }
    const ref = value as Record<string,string>
    return { name, path:ref.ref_audio_path, value:ref.prompt_text, language:ref.prompt_lang }
  })
}

export function voiceOptions(provider:Provider, source:Record<string,unknown>, rows:Emotion[]) {
  const result = { ...source }
  for (const {name,label,initial} of advanced[provider]) {
    const value = result[name]
    if (value == null || value === '') { delete result[name]; continue }
    if (typeof initial === 'number') {
      if (typeof value !== 'number' || !Number.isFinite(value)) throw Error(label+'需要填写数字')
      if (['top_k','seed'].includes(name) && !Number.isInteger(value)) throw Error(label+'需要填写整数')
    }
  }
  // 后端按去掉首尾空格的小写表情名匹配，避免相同名称互相覆盖。
  const emotions = new Map<string,unknown>()
  for (const row of rows) {
    const key = row.name.trim().toLowerCase()
    if (!key || !row.value.trim()) throw Error('请填写完整的表情名称和对应内容')
    if (emotions.has(key)) throw Error('表情名称重复，请检查 '+key)
    if (provider === 'gpt_sovits') {
      if (!row.path.trim()) throw Error('请填写表情对应的参考音频路径')
      emotions.set(key, { ref_audio_path:row.path.trim(), prompt_text:row.value.trim(), prompt_lang:row.language.trim() || 'zh' })
    } else emotions.set(key,row.value.trim())
  }
  if (mappings[provider]) result[mappings[provider]] = Object.fromEntries(emotions)
  return result
}
