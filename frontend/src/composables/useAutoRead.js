import { ref, computed, watch, nextTick, onMounted, onUnmounted } from 'vue'
import { useIntersectionObserver } from '@/composables/useIntersectionObserver'
import { useDebounce } from '@/composables/useDebounce'
import { batchMarkRead } from '@/api/content'

/**
 * 自动标记已读 composable
 * 通过 IntersectionObserver 检测卡片滚出视野顶部后自动标记已读
 *
 * v2 模型：已读状态投影在 `item.is_unread`（`false` = 已读，`true` = 未读）
 */
export function useAutoRead({ items, leftPanelRef, loadStats, contentStats }) {
  const hasScrolled = ref(false)
  const pendingReadIds = ref(new Set())
  const autoActivateTimer = ref(null)
  const AUTO_ACTIVATE_DELAY = 3000

  const itemMap = computed(() => new Map(items.value.map(i => [i.id, i])))
  const elementMap = new Map()

  function handleCardVisible(entry) {
    if (!hasScrolled.value) return
    if (!entry.rootBounds || entry.rootBounds.height === 0) return

    const itemId = entry.target.dataset.itemId
    const item = itemMap.value.get(itemId)

    if (!item || item.is_unread === false) return

    if (!entry.isIntersecting) {
      const topEdge = entry.rootBounds ? entry.rootBounds.top : 0
      if (entry.boundingClientRect.bottom < topEdge + 10) {
        markAsRead(itemId)
      }
    }
  }

  function markAsRead(itemId) {
    if (pendingReadIds.value.has(itemId)) return

    const item = itemMap.value.get(itemId)
    if (!item || item.is_unread === false) return

    pendingReadIds.value.add(itemId)

    // 乐观更新本地状态
    item.is_unread = false

    if (contentStats && contentStats.value) {
      if (contentStats.value.unread > 0) contentStats.value.unread--
      contentStats.value.read++
    }

    const el = elementMap.get(itemId)
    if (el) {
      unobserve(el)
      elementMap.delete(itemId)
    }

    debouncedBatchSubmit()
  }

  const debouncedBatchSubmit = useDebounce(async () => {
    if (pendingReadIds.value.size === 0) return

    const ids = Array.from(pendingReadIds.value)
    pendingReadIds.value.clear()

    try {
      await batchMarkRead(ids)
      loadStats()
    } catch (err) {
      console.error('批量标记已读失败:', err)
      ids.forEach(id => {
        const item = itemMap.value.get(id)
        if (item) {
          item.is_unread = true
        }
        pendingReadIds.value.add(id)
      })
      if (contentStats && contentStats.value) {
        contentStats.value.unread += ids.length
        contentStats.value.read = Math.max(0, contentStats.value.read - ids.length)
      }
    }
  }, 300)

  const { observe, unobserve, disconnect } = useIntersectionObserver(
    handleCardVisible,
    {
      root: leftPanelRef,
      threshold: [0, 0.1],
      rootMargin: '0px 0px 0px 0px'
    }
  )

  function isContainerScrollable() {
    const container = leftPanelRef.value
    if (!container) return false
    return container.scrollHeight > container.clientHeight
  }

  function checkAndActivateAutoRead() {
    if (hasScrolled.value) return

    if (autoActivateTimer.value) {
      clearTimeout(autoActivateTimer.value)
      autoActivateTimer.value = null
    }

    const container = leftPanelRef.value
    if (!container || items.value.length === 0) return

    if (!isContainerScrollable()) {
      autoActivateTimer.value = setTimeout(() => {
        if (!hasScrolled.value && !isContainerScrollable()) {
          hasScrolled.value = true
        }
      }, AUTO_ACTIVATE_DELAY)
    }
  }

  function syncObservers() {
    const container = leftPanelRef.value
    if (!container) return

    const cards = container.querySelectorAll('[data-item-id]')
    const currentIds = new Set()

    cards.forEach(card => {
      const itemId = card.dataset.itemId
      currentIds.add(itemId)

      const item = itemMap.value.get(itemId)
      if (!item || item.is_unread === false) return

      const existing = elementMap.get(itemId)
      if (existing === card) return

      if (existing) {
        unobserve(existing)
      }
      observe(card)
      elementMap.set(itemId, card)
    })

    for (const [itemId, el] of elementMap) {
      if (!currentIds.has(itemId)) {
        unobserve(el)
        elementMap.delete(itemId)
      }
    }

    checkAndActivateAutoRead()
  }

  watch(items, () => {
    nextTick(syncObservers)
  }, { flush: 'post' })

  const handleResize = useDebounce(() => {
    checkAndActivateAutoRead()
  }, 300)

  function reset() {
    disconnect()
    elementMap.clear()
    pendingReadIds.value.clear()
    nextTick(syncObservers)
  }

  onMounted(() => {
    const container = leftPanelRef.value
    if (container) {
      container.addEventListener('scroll', () => {
        hasScrolled.value = true
      }, { once: true })
    }
    window.addEventListener('resize', handleResize)
  })

  onUnmounted(() => {
    disconnect()
    pendingReadIds.value.clear()
    hasScrolled.value = false
    elementMap.clear()
    if (autoActivateTimer.value) {
      clearTimeout(autoActivateTimer.value)
    }
    window.removeEventListener('resize', handleResize)
  })

  return {
    hasScrolled,
    pendingReadIds,
    markAsRead,
    reset,
  }
}
