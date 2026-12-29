interface Summary {
  document_id: string
  title: string
  revision: number
  updated_at: string
}
interface Plan { owner: string; text: string; status: string; target_date?: string | null }
interface Daily {
  memory_date: string
  title: string
  memorable_moments: { kind: string; text: string }[]
  profile_facts: { kind: string; text: string }[]
  intentions: (Plan & { certainty: string })[]
  commitments: Plan[]
  reflections: { text: string }[]
}
interface TopicState { text: string; source_entry_ids: string[] }
interface TopicEntry {
  entry_id: string
  kind: string
  actor: string
  statement: string
  acquire_time: string
  occurrence_time?: string | null
  target_time?: string | null
  resolution?: string | null
}
interface Topic {
  topic: string
  topic_identity: string
  current_state: TopicState
  entries: TopicEntry[]
  segments: {
    cut_end_date: string | null
    segment_title: string
    topic_identity: string
    current_state?: TopicState | null
  }[]
}
interface Documents {
  daily: Daily
  topic: Topic
  event: { name: string; entries: TopicEntry[] }
  profile: { name: string; category: string; statement: string }
}
export type MemoryKind = keyof Documents
export type MemorySummary<K extends MemoryKind> = Summary & (K extends 'daily'
  ? { kind: 'daily'; memory_date: string }
  : K extends 'topic' ? { kind: 'topic' } : {})
export type MemoryDetail<K extends MemoryKind> = K extends MemoryKind
  ? MemorySummary<K> & { character_id: string; document: Documents[K] }
  : never
