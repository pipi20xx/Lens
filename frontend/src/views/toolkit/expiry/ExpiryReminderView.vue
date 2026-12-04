<script setup lang="ts">
/**
 * 到期提醒
 * 记录各种服务/会员的到期时间，到点通过现有通知通道提醒。
 * 核心逻辑在后端 /api/expiry/*，此处只做展示与编辑。
 */
import { ref, computed, onMounted } from 'vue'
import { expiryApi, type ExpiryItem, type ExpiryCycle } from '@/api/expiry'
import { useNotification, useConfirm } from '@/composables'
import GlassDialog from '@/components/common/GlassDialog.vue'

const { success, error: showError } = useNotification()
const { confirm } = useConfirm()

const items = ref<ExpiryItem[]>([])
const loading = ref(false)
const saving = ref(false)
const filter = ref('all')
const keyword = ref('')

const filters = [
  { title: '全部', value: 'all' },
  { title: '30 天内', value: 'soon' },
  { title: '已过期', value: 'overdue' },
]

const dialog = ref(false)
const editingId = ref<number | null>(null)
const form = ref<any>({
  name: '',
  site: '',
  expiry_date: '',
  cycle: 'none',
  amount: null,
  remind_days: 7,
  note: '',
  enabled: true,
})

const cycleOptions: { title: string; value: ExpiryCycle }[] = [
  { title: '一次性 / 不续', value: 'none' },
  { title: '每月', value: 'month' },
  { title: '每季', value: 'quarter' },
  { title: '每年', value: 'year' },
]

function pad(n: number) {
  return n < 10 ? `0${n}` : `${n}`
}
function todayStr() {
  const d = new Date()
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
}

async function load() {
  loading.value = true
  try {
    items.value = await expiryApi.list()
  } catch (e: any) {
    showError(e?.message || '加载失败')
  } finally {
    loading.value = false
  }
}

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase()
  return items.value
    .filter((it) => {
      const d = it.days_left ?? 99999
      if (filter.value === 'soon' && !(d >= 0 && d <= 30)) return false
      if (filter.value === 'overdue' && !(d < 0)) return false
      if (kw) {
        const hay = `${it.name} ${it.site || ''} ${it.note || ''}`.toLowerCase()
        if (!hay.includes(kw)) return false
      }
      return true
    })
    .slice()
    .sort((a, b) => (a.days_left ?? 99999) - (b.days_left ?? 99999))
})

const stats = computed(() => {
  let soon = 0
  let overdue = 0
  let next: ExpiryItem | null = null
  for (const it of items.value) {
    const d = it.days_left
    if (d === null || d === undefined) continue
    if (d < 0) overdue++
    else if (d <= 30) soon++
    if (d >= 0 && (next === null || d < (next.days_left ?? 99999))) next = it
  }
  return { total: items.value.length, soon, overdue, next }
})

const nextText = computed(() => {
  const n = stats.value.next
  if (!n) return '—'
  const d = n.days_left ?? 0
  return d === 0 ? '今天' : `${d} 天`
})

function statusMeta(it: ExpiryItem): { color: string; label: string } {
  const d = it.days_left
  if (d === null || d === undefined) return { color: 'grey', label: '无日期' }
  if (d < 0) return { color: 'error', label: `已过期 ${-d} 天` }
  if (d === 0) return { color: 'error', label: '今天到期' }
  if (d <= 30) return { color: 'warning', label: `${d} 天后到期` }
  return { color: 'success', label: `${d} 天后` }
}

function leftText(it: ExpiryItem) {
  const d = it.days_left
  if (d === null || d === undefined) return '—'
  if (d < 0) return '已过期'
  if (d === 0) return '今天'
  return `剩 ${d} 天`
}

function cycleLabel(c: string) {
  const map: Record<string, string> = { month: '每月', quarter: '每季', year: '每年' }
  return map[c] ? `${map[c]}续费` : ''
}

function domainOf(url: string) {
  if (!url) return ''
  try {
    const u = url.includes('://') ? new URL(url) : new URL(`https://${url}`)
    return u.hostname.replace(/^www\./, '')
  } catch {
    return url
  }
}

function siteHref(url: string) {
  if (!url) return '#'
  return /^https?:\/\//i.test(url) ? url : `https://${url}`
}

function initialOf(name: string) {
  return (name || '?').trim().charAt(0).toUpperCase()
}

function openAdd() {
  editingId.value = null
  form.value = {
    name: '',
    site: '',
    expiry_date: todayStr(),
    cycle: 'none',
    amount: null,
    remind_days: 7,
    note: '',
    enabled: true,
  }
  dialog.value = true
}

function openEdit(it: ExpiryItem) {
  editingId.value = it.id
  form.value = {
    name: it.name,
    site: it.site || '',
    expiry_date: it.expiry_date,
    cycle: it.cycle || 'none',
    amount: it.amount,
    remind_days: it.remind_days,
    note: it.note || '',
    enabled: it.enabled,
  }
  dialog.value = true
}

async function save() {
  if (!form.value.name || !String(form.value.name).trim()) {
    showError('请填写名称')
    return
  }
  if (!form.value.expiry_date) {
    showError('请选择到期日')
    return
  }
  saving.value = true
  try {
    const payload: any = { ...form.value, name: String(form.value.name).trim() }
    if (payload.amount === '' || payload.amount === undefined) payload.amount = null
    if (payload.remind_days === '' || payload.remind_days === undefined) payload.remind_days = 7
    if (editingId.value) {
      await expiryApi.update(editingId.value, payload)
      success('已更新')
    } else {
      await expiryApi.create(payload)
      success('已添加')
    }
    dialog.value = false
    await load()
  } catch (e: any) {
    showError(e?.message || '保存失败')
  } finally {
    saving.value = false
  }
}

async function remove(it: ExpiryItem) {
  const ok = await confirm({
    title: '删除记录',
    content: `确定删除「${it.name}」吗？`,
    confirmText: '删除',
    confirmColor: 'error',
  })
  if (!ok) return
  try {
    await expiryApi.remove(it.id)
    success('已删除')
    await load()
  } catch (e: any) {
    showError(e?.message || '删除失败')
  }
}

async function renew(it: ExpiryItem) {
  try {
    await expiryApi.renew(it.id)
    success('已顺延到下一个周期')
    await load()
  } catch (e: any) {
    showError(e?.message || '操作失败')
  }
}

async function checkNow() {
  try {
    const r = await expiryApi.checkNow()
    success(`已检查，本次推送 ${r.notified} 项`)
    await load()
  } catch (e: any) {
    showError(e?.message || '检查失败')
  }
}

onMounted(load)
</script>

<template>
  <v-container fluid class="pa-6">
    <h1 class="text-h5 font-weight-bold mb-2">
      <v-icon start>mdi-calendar-clock-outline</v-icon>
      到期提醒
    </h1>
    <p class="text-body-2 text-medium-emphasis mb-6">
      记录各种服务 / 会员的到期时间，到期前通过已配置的通知渠道（如 Telegram）提醒你。
    </p>

    <!-- 概览 -->
    <v-row class="mb-4">
      <v-col cols="6" md="3">
        <v-card class="liquid-glass-card pa-4" rounded="xl">
          <div class="text-h5 font-weight-bold">{{ stats.total }}</div>
          <div class="text-caption text-medium-emphasis">共计记录</div>
        </v-card>
      </v-col>
      <v-col cols="6" md="3">
        <v-card class="liquid-glass-card pa-4" rounded="xl">
          <div class="text-h5 font-weight-bold text-warning">{{ stats.soon }}</div>
          <div class="text-caption text-medium-emphasis">30 天内到期</div>
        </v-card>
      </v-col>
      <v-col cols="6" md="3">
        <v-card class="liquid-glass-card pa-4" rounded="xl">
          <div class="text-h5 font-weight-bold text-error">{{ stats.overdue }}</div>
          <div class="text-caption text-medium-emphasis">已过期</div>
        </v-card>
      </v-col>
      <v-col cols="6" md="3">
        <v-card class="liquid-glass-card pa-4" rounded="xl">
          <div class="text-h5 font-weight-bold text-success">{{ nextText }}</div>
          <div class="text-caption text-medium-emphasis text-truncate">
            最近到期{{ stats.next ? `：${stats.next.name}` : '' }}
          </div>
        </v-card>
      </v-col>
    </v-row>

    <!-- 工具栏 -->
    <div class="d-flex flex-wrap ga-2 mb-4 align-center">
      <v-text-field
        v-model="keyword"
        prepend-inner-icon="mdi-magnify"
        placeholder="搜索名称、平台或备注..."
        variant="outlined"
        density="compact"
        hide-details
        clearable
        style="max-width: 240px"
      />
      <v-btn
        v-for="f in filters"
        :key="f.value"
        :variant="filter === f.value ? 'tonal' : 'text'"
        :color="filter === f.value ? 'primary' : undefined"
        size="small"
        @click="filter = f.value"
      >
        {{ f.title }}
      </v-btn>
      <v-spacer />
      <v-btn variant="tonal" color="warning" size="small" prepend-icon="mdi-bell-ring-outline" @click="checkNow">
        立即检查推送
      </v-btn>
      <v-btn variant="tonal" color="info" size="small" :loading="loading" prepend-icon="mdi-refresh" @click="load">
        刷新
      </v-btn>
      <v-btn variant="tonal" color="primary" size="small" prepend-icon="mdi-plus" @click="openAdd">
        新增记录
      </v-btn>
    </div>

    <v-progress-linear v-if="loading" indeterminate color="primary" class="mb-4" />

    <!-- 列表 -->
    <v-card class="liquid-glass-card" rounded="xl">
      <v-table class="bg-transparent">
        <thead>
          <tr>
            <th>名称</th>
            <th>平台</th>
            <th>到期日</th>
            <th>剩余</th>
            <th>状态</th>
            <th class="text-right">操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-if="!loading && filtered.length === 0">
            <td colspan="6" class="text-center py-8 text-medium-emphasis">
              <v-icon size="48" color="grey" class="mb-2">
                {{ items.length === 0 ? 'mdi-calendar-blank-outline' : 'mdi-magnify-close' }}
              </v-icon>
              <div>{{ items.length === 0 ? '还没有记录，点右上角「新增记录」开始吧。' : '没有匹配的记录' }}</div>
            </td>
          </tr>
          <tr v-for="it in filtered" :key="it.id">
            <td>
              <div class="d-flex align-center ga-2">
                <v-avatar color="primary" size="32" rounded="lg" class="flex-shrink-0">
                  <span class="text-white text-caption font-weight-bold">{{ initialOf(it.name) }}</span>
                </v-avatar>
                <div style="min-width: 0">
                  <div class="font-weight-medium">{{ it.name }}</div>
                  <div v-if="it.note" class="text-caption text-medium-emphasis text-truncate" style="max-width: 220px">
                    {{ it.note }}
                  </div>
                </div>
              </div>
            </td>
            <td>
              <a
                v-if="it.site"
                :href="siteHref(it.site)"
                target="_blank"
                class="text-decoration-none text-medium-emphasis"
                style="font-size: 12px"
              >
                {{ domainOf(it.site) }}
              </a>
              <span v-else class="text-medium-emphasis">-</span>
              <span v-if="it.amount !== null && it.amount !== undefined" class="text-caption text-medium-emphasis ml-1">
                ￥{{ it.amount }}
              </span>
            </td>
            <td class="text-medium-emphasis" style="font-size: 13px">{{ it.expiry_date }}</td>
            <td>{{ leftText(it) }}</td>
            <td>
              <v-chip :color="statusMeta(it).color" size="x-small" variant="tonal">{{ statusMeta(it).label }}</v-chip>
              <v-chip v-if="it.cycle && it.cycle !== 'none'" size="x-small" variant="text" class="ml-1">
                {{ cycleLabel(it.cycle) }}
              </v-chip>
              <v-chip v-if="!it.enabled" size="x-small" variant="text" color="grey" class="ml-1">已停用</v-chip>
            </td>
            <td class="text-right" style="white-space: nowrap">
              <v-btn
                v-if="it.cycle && it.cycle !== 'none'"
                icon
                variant="tonal"
                size="x-small"
                color="info"
                title="已续费，顺延一个周期"
                @click="renew(it)"
              >
                <v-icon size="14">mdi-autorenew</v-icon>
              </v-btn>
              <v-btn icon variant="tonal" size="x-small" color="primary" class="ml-1" title="编辑" @click="openEdit(it)">
                <v-icon size="14">mdi-pencil-outline</v-icon>
              </v-btn>
              <v-btn icon variant="tonal" size="x-small" color="error" class="ml-1" title="删除" @click="remove(it)">
                <v-icon size="14">mdi-delete-outline</v-icon>
              </v-btn>
            </td>
          </tr>
        </tbody>
      </v-table>
    </v-card>

    <!-- 新增 / 编辑弹窗 -->
    <GlassDialog
      v-model="dialog"
      :max-width="540"
      icon="mdi-calendar-clock-outline"
      :title="editingId ? '编辑记录' : '新增记录'"
    >
      <v-text-field
        v-model="form.name"
        label="名称 *"
        placeholder="例如：QQ 会员 / 网易云黑胶 VIP"
        variant="outlined"
        density="compact"
        class="mb-3"
      />
      <v-text-field
        v-model="form.site"
        label="网站 / 平台（可选）"
        placeholder="例如：vip.qq.com"
        variant="outlined"
        density="compact"
        class="mb-3"
      />
      <v-row dense>
        <v-col cols="12" sm="6">
          <v-text-field v-model="form.expiry_date" label="到期日 *" type="date" variant="outlined" density="compact" />
        </v-col>
        <v-col cols="12" sm="6">
          <v-select
            v-model="form.cycle"
            :items="cycleOptions"
            item-title="title"
            item-value="value"
            label="续费周期"
            variant="outlined"
            density="compact"
          />
        </v-col>
      </v-row>
      <v-row dense>
        <v-col cols="12" sm="6">
          <v-text-field
            v-model.number="form.amount"
            label="金额（可选）"
            type="number"
            prefix="￥"
            variant="outlined"
            density="compact"
          />
        </v-col>
        <v-col cols="12" sm="6">
          <v-text-field
            v-model.number="form.remind_days"
            label="提前几天提醒"
            type="number"
            variant="outlined"
            density="compact"
          />
        </v-col>
      </v-row>
      <v-textarea
        v-model="form.note"
        label="备注（可选）"
        rows="2"
        variant="outlined"
        density="compact"
        class="mt-3"
      />
      <v-switch v-model="form.enabled" color="primary" density="compact" hide-details label="启用提醒" class="mt-2" />
      <template #actions>
        <v-btn color="primary" variant="tonal" prepend-icon="mdi-content-save-outline" :loading="saving" @click="save">
          保存
        </v-btn>
      </template>
    </GlassDialog>
  </v-container>
</template>
