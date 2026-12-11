<script setup lang="ts">
/**
 * EmptyState — 统一空状态占位
 *
 * 收口各页面手写的「图标 + 标题 + 说明」空态，避免每处各写一套、
 * 图标尺寸/间距/文案风格不一致。默认样式对齐现有内联空态
 * （居中、py-12、muted 文字、64px 灰图标）。
 *
 * 用法：
 *   <EmptyState icon="mdi-webhook" title="暂无 Webhook 日志" description="..." />
 */
defineOptions({ name: 'EmptyState' })

withDefaults(
  defineProps<{
    icon?: string
    iconColor?: string
    title?: string
    description?: string
  }>(),
  {
    icon: 'mdi-inbox-outline',
    iconColor: 'grey',
    title: '暂无数据',
    description: '',
  },
)
</script>

<template>
  <div class="empty-state text-center text-medium-emphasis">
    <v-icon :icon="icon" :color="iconColor" size="64" class="empty-state__icon" />
    <div class="empty-state__title">{{ title }}</div>
    <div v-if="description" class="empty-state__desc text-caption mt-2">{{ description }}</div>
  </div>
</template>

<style scoped>
.empty-state {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  inline-size: 100%;
  padding: 48px 16px;
}

.empty-state__icon {
  margin-block-end: 16px;
}

.empty-state__title {
  font-size: 1rem;
  line-height: 1.5;
}

.empty-state__desc {
  max-inline-size: 42ch;
}
</style>
