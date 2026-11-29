import api from './index'

export function listEbooks(params = {}) {
  return api.get('/content', { params: { ...params, kind: 'book' } })
}

export function getEbookDetail(contentId) {
  return api.get(`/content/${contentId}`)
}

export function deleteEbook(contentId) {
  return api.delete(`/content/${contentId}`)
}

// Annotations -> 统一走 item_events 事件流接口
export function listAnnotations(contentId, params = {}) {
  const { group_by_chapter, ...rest } = params
  return api.get('/content/events', {
    params: {
      ...rest,
      content_id: contentId,
      type: rest.type || 'highlight,note',
      ...(group_by_chapter ? { group_by_location: true } : {}),
    },
  })
}

export function listAllAnnotations(params = {}) {
  return api.get('/content/events', {
    params: {
      ...params,
      kind: 'book',
      type: params.type || 'highlight,note',
    },
  })
}

export async function createAnnotation(contentId, data = {}) {
  const evType = data.type || (data.note && !data.selected_text ? 'note' : 'highlight')
  const meta = { color: data.color || 'yellow' }
  if (data.cfi_range) meta.cfi_range = data.cfi_range
  if (data.section_index != null) meta.section_index = data.section_index

  const res = await api.post(`/content/${contentId}/mark`, {
    event: {
      type: evType,
      text: data.selected_text ?? data.text ?? null,
      note: data.note ?? null,
      location: data.location ?? null,
      meta,
    },
  })
  if (res?.code === 0 && res.data?.event) {
    return { ...res, data: res.data.event }
  }
  return res
}

export function updateAnnotation(contentId, annId, data) {
  return api.patch(`/content/${contentId}/events/${annId}`, data)
}

export function deleteAnnotation(contentId, annId) {
  return api.delete(`/content/${contentId}/events/${annId}`)
}

export function listRecentAnnotations(limit = 10) {
  return api.get('/content/events', {
    params: { kind: 'book', type: 'highlight,note', page: 1, page_size: limit },
  })
}

// Metadata
export function updateEbookMetadata(contentId, data) {
  return api.put(`/content/${contentId}/book-meta`, data)
}

export function searchBookMetadata(contentId, { query, title, author, isbn } = {}) {
  const params = {}
  if (query) params.query = query
  if (title) params.title = title
  if (author) params.author = author
  if (isbn) params.isbn = isbn
  return api.get(`/content/${contentId}/book-meta/search`, { params })
}

export function applyBookMetadata(contentId, data) {
  return api.post(`/content/${contentId}/book-meta/apply`, data)
}

export function getEbookFilters() {
  return api.get('/content/facets', { params: { kind: 'book' } })
}

// Ebook Sync (Apple Books / 微信读书等)
export function getEbookSyncStatus(sourceId) {
  const params = { domain: 'ebook', ...(sourceId ? { source_id: sourceId } : {}) }
  return api.get('/sync/push-status', { params })
}

export function setupEbookSync(sourceType = 'sync.apple_books') {
  return api.post('/sync/setup', { source_type: sourceType })
}
