/**
 * 可嵌入视频 URL 判定（三个详情组件共用）
 *
 * 必须与 iframe-video-player.vue 的 embedUrl 转换能力保持一致：
 * 只认能真正转成 embed 地址的 URL 形态。t.bilibili.com 动态页、
 * B站空间页等虽然含 bilibili.com，但无法嵌入——误判会渲染出
 * 「不支持的视频平台」黑框，把普通动态帖的正文挤到下面（2026-12-15 修复）。
 */

const BILI_VIDEO_RE = /bilibili\.com\/video\/(?:BV[a-zA-Z0-9]+|av\d+)/i
const YT_WATCH_RE = /youtube\.com\/watch\?(?:[^#]*&)?v=[\w-]+/
const YT_SHORTS_RE = /youtube\.com\/shorts\/[\w-]+/
const YT_BE_RE = /youtu\.be\/[\w-]+/

export function isEmbeddableVideoUrl(url) {
  if (!url) return false
  return (
    BILI_VIDEO_RE.test(url) ||
    YT_WATCH_RE.test(url) ||
    YT_SHORTS_RE.test(url) ||
    YT_BE_RE.test(url)
  )
}