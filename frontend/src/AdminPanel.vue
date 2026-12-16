<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, ref } from 'vue'
import 'element-plus/es/components/dropdown/style/css'
import { ElDropdown, ElDropdownMenu, ElDropdownItem, ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, api, json, roleNames, type User } from './api'
import ConfidenceAdmin from './ConfidenceAdmin.vue'
import ReviewTickets from './ReviewTickets.vue'
import GapAdmin from './GapAdmin.vue'
import FeedbackAdmin from './FeedbackAdmin.vue'
import CacheAdmin from './CacheAdmin.vue'

const props = defineProps<{ selfId: number; gapsEnabled: boolean; feedbackEnabled: boolean; createEmployeeOnOpen: boolean }>()
const emit = defineEmits<{ 'auth-expired': [] }>()

interface Account extends User { active: number; department: string | null }
interface AuditEvent { id: number; actor: string; action: string; target: string; created_at: string }
interface Overview {
  users: number; active_users: number; knowledge_bases: number; documents: number
  ready_documents: number; failed_documents: number; pending_documents: number; conversations: number
}

const overview = ref<Overview>()
const accounts = ref<Account[]>([])
const events = ref<AuditEvent[]>([])
const section = ref<'overview' | 'users' | 'audit' | 'confidence' | 'review' | 'gaps' | 'feedback' | 'cache'>(
  props.createEmployeeOnOpen ? 'users' : 'overview',
)
const tabs = [
  { id: 'overview', title: '运行概览' },
  { id: 'users', title: '用户管理' },
  { id: 'audit', title: '操作日志' },
  { id: 'confidence', title: '置信度明细' },
  { id: 'review', title: '人工工单' },
  { id: 'gaps', title: '知识缺口' },
  { id: 'feedback', title: '反馈复核' },
  { id: 'cache', title: '缓存指标' },
] as const
const visibleTabs = computed(() => tabs.filter(item => (item.id !== 'gaps' || props.gapsEnabled) && (item.id !== 'feedback' || props.feedbackEnabled)))
const busy = ref(false)
const filter = ref('')
const visibleAccounts = computed(() => accounts.value.filter(
  account => account.username.toLowerCase().includes(filter.value.trim().toLowerCase()),
))
const modal = ref(props.createEmployeeOnOpen)
const target = ref<Account>()
const username = ref('')
const password = ref('')
const role = ref<User['role']>('user')
const departmentOpen = ref(false)
const departmentAccount = ref<Account>()
const department = ref('')
const departments = ref<string[]>([])
const newDepartment = ref('')
const passwordMinLength = computed(() => target.value ? 5 : 12)
const valid = computed(() => [...password.value].length >= passwordMinLength.value && (target.value || (username.value.trim() && (!['department_admin','department_manager'].includes(role.value) || newDepartment.value.trim()))))
const formatTime = (value: string) => new Date(value).toLocaleString('zh-CN')

async function load() {
  const [stats, users, audit, options] = await Promise.all([
    api<Overview>('/admin/overview'), api<Account[]>('/admin/users'), api<AuditEvent[]>('/admin/audit'),
    api<string[]>('/departments'),
  ])
  overview.value = stats
  accounts.value = users
  events.value = audit
  departments.value = options
}

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
  } catch (error) {
    if (error === 'cancel' || error === 'close') return
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) {
      emit('auth-expired')
    }
    ElMessage.error(error instanceof Error ? error.message : '操作失败')
  } finally {
    busy.value = false
  }
}

function editDepartment(account: Account) {
  departmentAccount.value = account
  department.value = account.department || ''
  departmentOpen.value = true
}

async function saveDepartment() {
  if (!departmentAccount.value) return
  const id = departmentAccount.value.id
  await act(async () => {
    await api('/admin/users/' + id + '/department', json('PATCH', { department: department.value.trim() || null }))
    departmentOpen.value = false
    await load()
    ElMessage.success('部门已更新，员工页面会自动刷新')
  })
}

function openAccount(account?: Account) {
  target.value = account
  username.value = ''
  password.value = ''
  role.value = 'user'
  newDepartment.value = ''
  modal.value = true
}

async function saveAccount() {
  if (!valid.value) return
  await act(async () => {
    if (target.value) {
      await api('/admin/users/' + target.value.id + '/password', json('POST', { password: password.value }))
      ElMessage.success('密码已重置，该账号需要重新登录')
    } else {
      await api('/admin/users', json('POST', { username: username.value.trim(), password: password.value, role: role.value, department: newDepartment.value.trim() || null }))
      ElMessage.success('账号已创建')
    }
    password.value = ''
    modal.value = false
    await load()
  })
}

async function changeAccess(account: Account, nextRole: User['role'], active: boolean) {
  await act(async () => {
    const change = account.role !== nextRole ? '设为' + roleNames[nextRole] : active ? '启用' : '停用'
    await ElMessageBox.confirm(
      '将「' + account.username + '」' + change + '，现有登录将失效。',
      '确认修改账号权限',
      { type: 'warning', confirmButtonText: '确认', cancelButtonText: '取消' },
    )
    await api('/admin/users/' + account.id, json('PATCH', { role: nextRole, active }))
    ElMessage.success('账号权限已更新')
    await load()
  })
}

useLiveRefresh(async () => {
  if (busy.value || modal.value || departmentOpen.value) return
  if (section.value === 'overview') overview.value = await api<Overview>('/admin/overview')
  if (section.value === 'audit') events.value = await api<AuditEvent[]>('/admin/audit')
  if (section.value === 'users') accounts.value = await api<Account[]>('/admin/users')
}, 12000)
onMounted(() => act(load))
</script>

<template>
  <section class="main-pane admin-pane" aria-label="管理工作台">
    <header class="topbar">
      <div>
        <p class="eyebrow">超级管理员</p>
        <h1>管理工作台</h1>
        <p class="book-description">查看知识库运行情况，管理账号和权限，追踪管理操作。</p>
      </div>
      <el-button v-if="['overview', 'users', 'audit'].includes(section)" :loading="busy" @click="act(load)">刷新数据</el-button>
    </header>
    <div class="pane-tabs" aria-label="管理功能">
      <button v-for="item in visibleTabs" :key="item.id" type="button" :class="{ current: section === item.id }"
        :aria-pressed="section === item.id" @click="section = item.id">{{ item.title }}</button>
    </div>

    <section v-if="section === 'overview'" class="admin-content" aria-label="运行概览">
      <p v-if="!overview" role="status">{{ busy ? '正在加载…' : '暂无数据，可点击刷新数据重试。' }}</p>
      <template v-else>
        <div class="admin-metrics">
          <article><h2>知识库</h2><strong>{{ overview.knowledge_bases }}</strong><p>当前可用</p></article>
          <article><h2>文档</h2><strong>{{ overview.documents }}</strong><p>{{ overview.ready_documents }} 份可检索</p></article>
          <article><h2>用户</h2><strong>{{ overview.users }}</strong><p>{{ overview.active_users }} 个已启用</p></article>
          <article><h2>会话</h2><strong>{{ overview.conversations }}</strong><p>累计会话数</p></article>
        </div>
        <div class="admin-index">
          <h2>文档索引</h2>
          <div>
            <el-tag type="success" effect="plain">{{ overview.ready_documents }} 份可检索</el-tag>
            <el-tag type="info" effect="plain">{{ overview.pending_documents }} 份待处理</el-tag>
            <el-tag type="danger" effect="plain">{{ overview.failed_documents }} 份失败</el-tag>
          </div>
          <p class="admin-help">从左侧选择知识库，进入文档列表查看状态、上传、删除或重建索引。</p>
        </div>
      </template>
    </section>

    <section v-else-if="section === 'users'" class="admin-content" aria-label="用户管理">
      <div class="admin-toolbar">
        <el-input v-model="filter" aria-label="搜索用户名" placeholder="搜索用户名" clearable />
        <el-button type="primary" :disabled="busy" @click="openAccount()">＋ 新建账号</el-button>
      </div>
      <el-table :data="visibleAccounts" empty-text="没有匹配的账号">
        <el-table-column label="用户名" min-width="145">
          <template #default="{ row }">{{ row.username }} <small v-if="row.id === props.selfId">（当前账号）</small></template>
        </el-table-column>
        <el-table-column label="部门" min-width="135">
          <template #default="{ row }">
            <el-button link type="primary" :disabled="busy" :aria-label="'编辑 ' + row.username + ' 的部门'" @click="editDepartment(row)">
              {{ row.department || (row.role === 'admin' ? '未设置（管理全部）' : '待分配（仅公共）') }}
            </el-button>
          </template>
        </el-table-column>
        <el-table-column label="角色" width="105">
          <template #default="{ row }">{{ roleNames[row.role as User['role']] }}</template>
        </el-table-column>
        <el-table-column label="状态" width="95">
          <template #default="{ row }">
            <el-tag :type="row.active ? 'success' : 'info'" effect="plain">{{ row.active ? '已启用' : '已停用' }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" min-width="235">
          <template #default="{ row }">
            <span v-if="row.id === props.selfId" class="admin-help">可从左下角修改自己的密码</span>
            <template v-else>
              <el-button link type="primary" :disabled="busy" @click="openAccount(row)">重置密码</el-button>
              <el-dropdown trigger="click" :disabled="busy" @command="changeAccess(row, $event, !!row.active)">
                <el-button link type="primary">更改角色</el-button>
                <template #dropdown><el-dropdown-menu>
                  <el-dropdown-item v-for="(label, value) in roleNames" :key="value" :command="value"
                    :disabled="row.role === value || (['department_admin','department_manager'].includes(value) && !row.department)">{{ label }}</el-dropdown-item>
                </el-dropdown-menu></template>
              </el-dropdown>
              <el-button link :type="row.active ? 'danger' : 'primary'" :disabled="busy" @click="changeAccess(row, row.role, !row.active)">
                {{ row.active ? '停用' : '启用' }}
              </el-button>
            </template>
          </template>
        </el-table-column>
      </el-table>
    </section>

    <section v-else-if="section === 'audit'" class="admin-content" aria-label="操作日志">
      <p class="admin-help admin-log-note">最近 100 条管理操作。从工作台启用后开始记录。</p>
      <el-table :data="events" empty-text="暂无操作记录">
        <el-table-column label="时间" min-width="170">
          <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
        </el-table-column>
        <el-table-column prop="actor" label="操作人" min-width="110" show-overflow-tooltip />
        <el-table-column prop="action" label="操作" min-width="120" />
        <el-table-column prop="target" label="对象" min-width="150" show-overflow-tooltip />
      </el-table>
    </section>

    <GapAdmin v-else-if="section === 'gaps'" :global-admin="true" @auth-expired="emit('auth-expired')" />
    <FeedbackAdmin v-else-if="section === 'feedback'" :user-id="selfId" />
    <CacheAdmin v-else-if="section === 'cache'" />
    <ReviewTickets :user-id="selfId" v-else-if="section === 'review'" :global-admin="true" @auth-expired="emit('auth-expired')" />
    <ConfidenceAdmin v-else @auth-expired="emit('auth-expired')" />

    <el-dialog v-model="departmentOpen" title="编辑部门" width="min(440px, 94vw)" :close-on-click-modal="!busy">
      <form class="editor" @submit.prevent="saveDepartment">
        <p class="admin-help">{{ departmentAccount?.username }}</p>
        <label for="account-department">部门</label>
        <el-select id="account-department" v-model="department" filterable allow-create default-first-option clearable placeholder="选择部门，或留空待分配" :disabled="busy">
          <el-option v-for="item in departments" :key="item" :label="item" :value="item" />
        </el-select>
        <p class="admin-help">保存后，员工网页会自动更新所属部门和可访问的资料。</p>
        <div class="editor-actions">
          <el-button native-type="button" :disabled="busy" @click="departmentOpen = false">取消</el-button>
          <el-button type="primary" native-type="submit" :loading="busy">保存</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="modal" :title="target ? '重置密码 · ' + target.username : '新建账号'"
      width="min(440px, 94vw)" :close-on-click-modal="!busy" @closed="password = ''">
      <form class="editor" @submit.prevent="saveAccount">
        <template v-if="!target">
          <label for="account-username">用户名</label>
          <el-input id="account-username" v-model="username" maxlength="80" required />
          <label for="account-role">角色</label>
          <select id="account-role" v-model="role" class="admin-select">
            <option v-for="(label, value) in roleNames" :key="value" :value="value">{{ label }}</option>
          </select>
          <label for="new-account-department">所属部门</label>
          <el-select id="new-account-department" v-model="newDepartment" filterable allow-create default-first-option clearable :placeholder="['department_admin','department_manager'].includes(role) ? '请选择责任部门' : '待分配（仅公共文档）'" :maxlength="80">
            <el-option v-for="item in departments" :key="item" :label="item" :value="item" />
          </el-select>
          <p class="admin-help">部门管理员负责本部门的知识缺口。总管理员管理账号、全库资料和缺口复核。</p>
        </template>
        <label for="account-password">{{ target ? '新密码' : '初始密码' }}</label>
        <el-input id="account-password" v-model="password" type="password" :minlength="passwordMinLength" maxlength="256"
          autocomplete="new-password" :placeholder="'至少 ' + passwordMinLength + ' 个字符'" required show-password />
        <div class="editor-actions">
          <el-button native-type="button" :disabled="busy" @click="modal = false">取消</el-button>
          <el-button type="primary" native-type="submit" :loading="busy" :disabled="!valid">保存</el-button>
        </div>
      </form>
    </el-dialog>
  </section>
</template>
