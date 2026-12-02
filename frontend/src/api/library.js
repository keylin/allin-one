import api from './index'

export function importLibraryMarkdown(payload) {
  return api.post('/library/import', payload, { timeout: 120000 })
}

export function rebuildExports() {
  return api.post('/library/rebuild-exports', null, { timeout: 120000 })
}
