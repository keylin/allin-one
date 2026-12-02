import api from './index'

export function getTimeline(params = {}) {
  return api.get('/timeline', { params })
}

export function getActiveDates(month) {
  return api.get('/timeline/active-dates', { params: month ? { month } : {} })
}
