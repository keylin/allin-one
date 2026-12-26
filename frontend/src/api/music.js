import api from './index'

export function listMusic(params = {}) {
  return api.get('/music/', { params })
}

export function getMusicFacets() {
  return api.get('/music/facets')
}

export function getMusicStats() {
  return api.get('/music/stats')
}

export function getMusicSignals(params = {}) {
  return api.get('/music/signals', { params })
}

export function getMusicDetail(contentId) {
  return api.get(`/music/${contentId}`)
}

// 标记走通用统一接口（set:favorite/rating/tags 事件 → 投影）
export function markMusic(contentId, payload) {
  return api.post(`/content/${contentId}/mark`, payload)
}

// ---- 基本曲库管理（D48）----
export function editMusicMeta(contentId, payload) {
  return api.put(`/music/${contentId}/meta`, payload)
}

export function removeMusic(contentId) {
  return api.post(`/music/${contentId}/remove`)
}

export function batchRemoveMusic(contentIds) {
  return api.post('/music/batch-remove', { content_ids: contentIds })
}

export function createManualMusic(payload) {
  return api.post('/music/manual', payload)
}

export function deleteManualMusic(contentId) {
  return api.delete(`/music/manual/${contentId}`)
}

export function listMusicPlaylists() {
  return api.get('/music/playlists')
}

export function getPlaylistSongs(pid) {
  return api.get(`/music/playlists/${pid}/songs`)
}

export function setupMusicSync() {
  return api.post('/sync/setup', { source_type: 'sync.songloft' })
}

export const MUSIC_SORT_OPTIONS = [
  { value: 'last_played', label: '最近播放' },
  { value: 'play_count', label: '播放最多' },
  { value: 'rating', label: '我的评分' },
  { value: 'added', label: '最近添加' },
  { value: 'title', label: '标题' },
  { value: 'artist', label: '艺人' },
]

export function coverUrl(src) {
  // 后端已给可用 URL（内容寻址 /api/assets/blob/<sha>，同字节共享缓存）；兼容裸 asset id
  if (!src) return null
  return src.startsWith('/api/') ? src : `/api/assets/${src}`
}

export function formatDuration(seconds) {
  if (!seconds && seconds !== 0) return '-'
  const m = Math.floor(seconds / 60)
  const s = Math.round(seconds % 60)
  return `${m}:${String(s).padStart(2, '0')}`
}

export const OUTCOME_META = {
  completed: { label: '听完', class: 'bg-emerald-50 text-emerald-700 ring-emerald-200' },
  skipped: { label: '跳过', class: 'bg-rose-50 text-rose-700 ring-rose-200' },
  stopped: { label: '停止', class: 'bg-slate-100 text-slate-600 ring-slate-200' },
  unknown: { label: '未知', class: 'bg-amber-50 text-amber-700 ring-amber-200' },
}
