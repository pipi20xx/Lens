<script setup lang="ts">
/**
 * BackupTreeSelect — 树形目录多选（仿飞牛同步的选择交互）
 *
 * - 目录可自由展开/收起（子节点懒加载）
 * - 文件、文件夹前都有复选框
 * - 勾选父级 = 级联选中其下所有子项；部分选中时父级显示半选
 * - 绑定的 modelValue 是「相对源目录」的路径数组；空数组 = 备份整个源目录
 */
import { ref, reactive, computed, onMounted, watch } from 'vue'
import { backupApi } from '@/api/backup'

const props = defineProps<{
  modelValue: string[]
  rootPath: string
}>()
const emit = defineEmits<{ 'update:modelValue': [string[]] }>()

interface TreeNode {
  rel: string
  name: string
  isDir: boolean
  children: string[] | null // null = 未加载
  expanded: boolean
  loading: boolean
}

const nodes = reactive<Record<string, TreeNode>>({})
const rootReady = ref(false)
const error = ref('')

function norm(p: string) {
  return (p || '').replace(/\\/g, '/').replace(/^\/+|\/+$/g, '')
}
function joinRel(parent: string, name: string) {
  return parent ? `${parent}/${name}` : name
}
function absPathOf(rel: string) {
  const root = (props.rootPath || '').replace(/\/+$/, '')
  return rel ? `${root}/${rel}` : props.rootPath
}

async function loadChildren(rel: string) {
  const node = nodes[rel]
  if (node && node.children !== null) return
  if (node) node.loading = true
  try {
    const data = await backupApi.browsePath(absPathOf(rel))
    const items = data?.items || []
    const childRels: string[] = []
    for (const it of items) {
      const childRel = joinRel(rel, it.name)
      if (!nodes[childRel]) {
        nodes[childRel] = {
          rel: childRel,
          name: it.name,
          isDir: it.is_dir,
          children: it.is_dir ? null : [],
          expanded: false,
          loading: false,
        }
      }
      childRels.push(childRel)
    }
    childRels.sort((a, b) => {
      const na = nodes[a]
      const nb = nodes[b]
      if (na.isDir !== nb.isDir) return na.isDir ? -1 : 1
      return na.name.localeCompare(nb.name)
    })
    if (nodes[rel]) {
      nodes[rel].children = childRels
      nodes[rel].loading = false
    } else {
      nodes[rel] = { rel, name: '', isDir: true, children: childRels, expanded: true, loading: false }
    }
    rootReady.value = true
    error.value = ''
  } catch (e: any) {
    error.value = e?.message || '读取目录失败'
    if (nodes[rel]) {
      nodes[rel].children = []
      nodes[rel].loading = false
    }
  }
}

const visibleRows = computed(() => {
  const rows: { rel: string; depth: number }[] = []
  const walk = (parentRel: string, depth: number) => {
    const parent = nodes[parentRel]
    if (!parent || !parent.children) return
    for (const rel of parent.children) {
      const n = nodes[rel]
      if (!n) continue
      rows.push({ rel, depth })
      if (n.isDir && n.expanded) walk(rel, depth + 1)
    }
  }
  walk('', 0)
  return rows
})

// ---------- 选中态计算 ----------
const selection = computed<string[]>(() => (props.modelValue || []).map(norm).filter(Boolean))
const wholeSource = computed(() => selection.value.length === 0)

function isUnder(rel: string, root: string) {
  return rel === root || rel.startsWith(root + '/')
}
/** 'all' 全选；'partial' 半选；'none' 未选 */
function stateOf(rel: string): 'all' | 'partial' | 'none' {
  if (wholeSource.value) return 'all'
  const list = selection.value
  if (list.some((r) => isUnder(rel, r))) return 'all'
  if (list.some((r) => isUnder(r, rel))) return 'partial'
  return 'none'
}

function emitList(list: string[]) {
  const seen = new Set<string>()
  const out = list.filter((r) => {
    if (!r || seen.has(r)) return false
    seen.add(r)
    return true
  })
  emit('update:modelValue', out)
}

function includeSubtree(rel: string) {
  let list = selection.value.filter((r) => !isUnder(r, rel))
  if (!list.some((r) => isUnder(rel, r))) list.push(rel)
  emitList(list)
}

/** 把「整个源目录」减去 rel 表示出来：沿路径逐级补入兄弟节点 */
function excludeFromWhole(rel: string) {
  const list: string[] = []
  const chain = rel.split('/')
  let cur = ''
  for (const seg of chain) {
    const onPath = cur ? `${cur}/${seg}` : seg
    const parent = nodes[cur]
    const kids = parent?.children || []
    for (const childRel of kids) {
      if (childRel === onPath) continue
      list.push(childRel)
    }
    cur = onPath
  }
  emitList(list)
}

/** 从某个已全选的祖先中排除 rel：把祖先拆成「兄弟节点」的集合 */
function excludeUnderAncestor(rel: string, ancestor: string) {
  let list = selection.value.filter((r) => r !== ancestor)
  const chain = rel.slice(ancestor.length + 1).split('/')
  let cur = ancestor
  for (const seg of chain) {
    const onPath = cur ? `${cur}/${seg}` : seg
    const parent = nodes[cur]
    const kids = parent?.children || []
    for (const childRel of kids) {
      if (childRel === onPath) continue
      list.push(childRel)
    }
    cur = onPath
  }
  emitList(list)
}

function excludeSubtree(rel: string) {
  const list = selection.value
  if (wholeSource.value) {
    excludeFromWhole(rel)
    return
  }
  if (list.includes(rel)) {
    emitList(list.filter((r) => r !== rel))
    return
  }
  const ancestor = list.find((r) => r !== rel && isUnder(rel, r))
  if (ancestor) excludeUnderAncestor(rel, ancestor)
}

function toggle(rel: string) {
  const st = stateOf(rel)
  if (st === 'all') excludeSubtree(rel)
  else includeSubtree(rel)
}

function onLabelClick(rel: string) {
  const n = nodes[rel]
  if (n?.isDir) toggleExpand(rel)
  else toggle(rel)
}

function toggleExpand(rel: string) {
  const n = nodes[rel]
  if (!n || !n.isDir) return
  if (!n.expanded) {
    n.expanded = true
    if (n.children === null) loadChildren(rel)
  } else {
    n.expanded = false
  }
}

function reset() {
  for (const key of Object.keys(nodes)) delete nodes[key]
  rootReady.value = false
  error.value = ''
  nodes[''] = { rel: '', name: '', isDir: true, children: null, expanded: true, loading: false }
  loadChildren('')
}

onMounted(reset)
watch(() => props.rootPath, reset)
</script>

<template>
  <div class="tree-select">
    <div class="text-caption text-medium-emphasis mb-2">
      <v-icon size="14" start>mdi-information-outline</v-icon>
      勾选目录会级联选中其下全部文件/文件夹；不勾选任何项时表示备份整个源目录。
    </div>
    <v-alert v-if="error" type="warning" variant="tonal" density="compact" class="mb-2">{{ error }}</v-alert>

    <div class="tree-body">
      <div v-if="!rootReady" class="text-center py-4">
        <v-progress-circular indeterminate size="24" color="primary" />
      </div>

      <div
        v-for="row in visibleRows"
        :key="row.rel"
        class="tree-row"
        :style="{ paddingLeft: row.depth * 22 + 'px' }"
      >
        <v-btn
          v-if="nodes[row.rel]?.isDir"
          icon
          variant="text"
          size="x-small"
          class="tree-caret"
          @click="toggleExpand(row.rel)"
        >
          <v-icon size="16">{{ nodes[row.rel]?.expanded ? 'mdi-chevron-down' : 'mdi-chevron-right' }}</v-icon>
        </v-btn>
        <span v-else class="tree-caret-spacer" />

        <v-checkbox
          :model-value="stateOf(row.rel) === 'all'"
          :indeterminate="stateOf(row.rel) === 'partial'"
          density="compact"
          hide-details
          class="tree-check"
          @update:model-value="toggle(row.rel)"
        />

        <v-icon size="16" :color="nodes[row.rel]?.isDir ? 'warning' : 'grey'" class="mr-1">
          {{ nodes[row.rel]?.isDir ? (nodes[row.rel]?.expanded ? 'mdi-folder-open' : 'mdi-folder') : 'mdi-file-outline' }}
        </v-icon>
        <span
          class="row-name"
          :class="{ 'tree-dir': nodes[row.rel]?.isDir }"
          @click="onLabelClick(row.rel)"
        >{{ nodes[row.rel]?.name }}</span>
        <v-progress-circular v-if="nodes[row.rel]?.loading" indeterminate size="14" width="2" class="ml-2" />
      </div>

      <div v-if="rootReady && visibleRows.length === 0" class="text-center py-4 text-medium-emphasis text-body-2">
        空目录
      </div>
    </div>
  </div>
</template>

<style scoped>
.tree-body {
  max-height: 46vh;
  overflow-y: auto;
  border: 1px solid rgba(var(--v-theme-on-surface), 0.12);
  border-radius: 8px;
  padding: 4px 6px;
}
.tree-row {
  display: flex;
  align-items: center;
  min-height: 32px;
  border-radius: 6px;
}
.tree-row:hover {
  background: rgba(var(--v-theme-on-surface), 0.06);
}
.tree-caret {
  flex: 0 0 auto;
}
.tree-caret-spacer {
  display: inline-block;
  width: 26px;
  flex: 0 0 26px;
}
.tree-check {
  flex: 0 0 auto;
  margin-inline-end: 4px;
}
.row-name {
  font-weight: 500;
  font-size: 14px;
  color: rgb(var(--v-theme-on-surface));
  cursor: pointer;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.tree-dir {
  font-weight: 600;
}
</style>
