<script setup lang="ts">
/**
 * AsyncState — 统一「加载 / 错误 / 空」三态容器
 *
 * 用一个组件收口各页面手写的
 *   <div v-if="loading">…</div>
 *   <EmptyState v-else-if="error" …/>
 *   <div v-else-if="!items.length">…</div>
 *   <template v-else>…</template>
 * 三/四段式结构，避免每个页面各写一套、样式和文案不统一。
 *
 * 用法：
 *   <AsyncState :loading="loading && !items.length" :error="error" :empty="!loading && !items.length" empty-title="暂无数据">
 *     <template #loading>…自定义加载态（默认波浪点）…</template>
 *     <template #empty>…自定义空态…</template>
 *     <!-- 默认插槽：真正的内容 -->
 *     <MyList :items="items" />
 *   </AsyncState>
 *
 * 各插槽均为可选，未提供时使用内置默认（LoadingBanner / EmptyState）。
 * 注意：调用方一般应传 `loading && !items.length`（仅在首屏/无数据时占位），
 * 这样刷新时旧内容保留、不会整块闪烁。
 */
import LoadingBanner from './LoadingBanner.vue'
import EmptyState from './EmptyState.vue'

defineOptions({ name: 'AsyncState' })

withDefaults(
  defineProps<{
    loading?: boolean
    error?: string | null
    empty?: boolean
    loadingText?: string
    emptyIcon?: string
    emptyTitle?: string
    emptyDescription?: string
    errorTitle?: string
  }>(),
  {
    loading: false,
    error: null,
    empty: false,
    loadingText: '',
    emptyIcon: 'mdi-inbox-outline',
    emptyTitle: '暂无数据',
    emptyDescription: '',
    errorTitle: '加载失败',
  },
)
</script>

<template>
  <div v-if="loading" class="async-state" aria-busy="true" aria-live="polite">
    <slot name="loading">
      <LoadingBanner :text="loadingText" />
    </slot>
  </div>

  <div v-else-if="error" class="async-state">
    <slot name="error">
      <EmptyState
        icon="mdi-alert-circle-outline"
        icon-color="error"
        :title="errorTitle"
        :description="String(error)"
      />
    </slot>
  </div>

  <div v-else-if="empty" class="async-state">
    <slot name="empty">
      <EmptyState :icon="emptyIcon" :title="emptyTitle" :description="emptyDescription" />
    </slot>
  </div>

  <slot v-else />
</template>

<style scoped>
.async-state {
  inline-size: 100%;
}
</style>
