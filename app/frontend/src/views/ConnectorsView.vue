<template>
  <div class="connectors-view">
    <header class="page-header">
      <h1>Claude connector</h1>
      <p class="subtitle">
        Use the AdvanDEB knowledge base from Claude Desktop, claude.ai or Claude Code. Claude can
        then search the literature, read passages, look up stylized facts and their evidence,
        and explore taxa and the knowledge graph, with your account's access. The connector is
        read-only: nothing in AdvanDEB can be changed through it.
      </p>
    </header>

    <section class="card">
      <h2>Server address</h2>
      <div class="url-row">
        <code class="url">{{ mcpUrl }}</code>
        <button class="btn small" @click="copy(mcpUrl, 'Address copied')">Copy</button>
      </div>
      <p v-if="info && !info.enabled" class="warn">The connector is currently disabled on this server.</p>
    </section>

    <section class="card">
      <h2>Claude Desktop and claude.ai</h2>
      <ol class="steps">
        <li>Open <strong>Settings → Connectors</strong> and choose <strong>Add custom connector</strong>.</li>
        <li>Name it <em>AdvanDEB</em> and paste the server address above. Leave the OAuth fields empty.</li>
        <li>Press <strong>Connect</strong>. A browser tab opens here at AdvanDEB; sign in if asked and approve.</li>
      </ol>
      <p class="muted note">
        The approval appears below as an <em>OAuth</em> entry. Revoke it to disconnect Claude.
        A connector added on claude.ai is also available in Claude Desktop and the Claude mobile apps.
      </p>
    </section>

    <section class="card">
      <h2>Claude Code</h2>
      <p class="muted note">Sign in through the browser (recommended):</p>
      <div class="cmd-row">
        <pre class="cmd">{{ oauthCommand }}</pre>
        <button class="btn small" @click="copy(oauthCommand, 'Command copied')">Copy</button>
      </div>
      <p class="muted note">
        Then run <code>/mcp</code> inside Claude Code and choose <em>Authenticate</em>. Or use a
        personal token (below) instead of the browser sign-in:
      </p>
      <div class="cmd-row">
        <pre class="cmd">{{ tokenCommand('<your token>') }}</pre>
      </div>
    </section>

    <section class="card">
      <h2>Personal tokens</h2>
      <p class="muted note">
        For Claude Code, scripts, or any MCP client that takes a bearer token. A token speaks for
        your account until it expires or you revoke it. Treat it like a password. Changing your
        password, being signed out of all sessions, or suspension also ends it.
      </p>
      <form class="add-form" @submit.prevent="onCreate">
        <div class="field grow">
          <label for="token-name">Name</label>
          <input id="token-name" v-model="form.name" type="text" maxlength="80" placeholder="e.g. laptop – Claude Code" />
        </div>
        <div class="field">
          <label for="token-days">Expires after</label>
          <select id="token-days" v-model.number="form.days">
            <option v-for="d in dayOptions" :key="d" :value="d">{{ d }} days</option>
          </select>
        </div>
        <button type="submit" class="btn primary" :disabled="creating">
          {{ creating ? 'Creating…' : 'Create token' }}
        </button>
      </form>

      <div v-if="fresh" class="fresh" role="status">
        <p><strong>Copy your token now.</strong> It will not be shown again.</p>
        <div class="url-row">
          <code class="url secret">{{ fresh.token }}</code>
          <button class="btn small" @click="copy(fresh.token, 'Token copied')">Copy</button>
        </div>
        <p class="muted note">Add it to Claude Code with:</p>
        <div class="cmd-row">
          <pre class="cmd">{{ tokenCommand(fresh.token) }}</pre>
          <button class="btn small" @click="copy(tokenCommand(fresh.token), 'Command copied')">Copy</button>
        </div>
        <button class="btn small" @click="fresh = null">Done</button>
      </div>
    </section>

    <section class="card">
      <h2>Active connections</h2>
      <p v-if="loading" class="muted">Loading…</p>
      <p v-else-if="tokens.length === 0" class="muted">No tokens or connected clients yet.</p>
      <div v-else v-scroll-region="'Connector tokens'" class="table-scroll">
        <table class="keys-table">
          <thead>
            <tr>
              <th>Name</th>
              <th>Type</th>
              <th>Token</th>
              <th>Created</th>
              <th>Expires</th>
              <th>Last used</th>
              <th>Calls</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="t in tokens" :key="t.id" :class="{ dead: t.status !== 'active' }">
              <td>{{ t.name }}</td>
              <td>{{ t.kind === 'oauth' ? 'OAuth' : 'Personal' }}</td>
              <td><code>{{ t.token_hint }}</code></td>
              <td>{{ t.created_at ? formatDateTime(t.created_at) : '—' }}</td>
              <td>
                <span v-if="t.status === 'revoked'" class="badge">revoked</span>
                <span v-else-if="t.status === 'expired'" class="badge">expired</span>
                <span v-else>{{ t.expires_at ? formatDateTime(t.expires_at) : '—' }}</span>
              </td>
              <td>{{ t.last_used_at ? formatDateTime(t.last_used_at) : 'never' }}</td>
              <td>{{ t.use_count }}</td>
              <td class="actions">
                <button
                  v-if="t.status === 'active'"
                  class="btn small danger"
                  :disabled="revokingId === t.id"
                  @click="onRevoke(t)"
                >
                  Revoke
                </button>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { vScrollRegion } from '@/directives/scrollRegion'
import { formatDateTime } from '@/utils/format'
import { useNotificationsStore } from '@/stores/notifications'
import { useDialogStore } from '@/stores/dialog'
import {
  createToken,
  getConnectorInfo,
  listTokens,
  revokeToken,
  type ConnectorInfo,
  type ConnectorToken,
  type CreatedToken,
} from '@/utils/connectorsApi'

const notifs = useNotificationsStore()
const dialog = useDialogStore()

const info = ref<ConnectorInfo | null>(null)
const tokens = ref<ConnectorToken[]>([])
const loading = ref(true)
const creating = ref(false)
const revokingId = ref<string | null>(null)
const fresh = ref<CreatedToken | null>(null)
const form = reactive({ name: '', days: 90 })

const mcpUrl = computed(() => info.value?.mcp_url || `${window.location.origin}/api/mcp`)
const dayOptions = computed(() => {
  const max = info.value?.max_days ?? 365
  return [30, 90, 180, 365].filter(d => d <= max)
})
const oauthCommand = computed(() => `claude mcp add --transport http advandeb ${mcpUrl.value}`)

function tokenCommand(token: string): string {
  return `claude mcp add --transport http advandeb ${mcpUrl.value} --header "Authorization: Bearer ${token}"`
}

async function copy(text: string, message: string) {
  try {
    await navigator.clipboard.writeText(text)
    notifs.success(message)
  } catch {
    notifs.error('Copy failed. Select the text and copy it by hand.')
  }
}

async function refresh() {
  loading.value = true
  try {
    tokens.value = await listTokens()
  } catch {
    // the api interceptor toasts
  } finally {
    loading.value = false
  }
}

async function onCreate() {
  creating.value = true
  try {
    fresh.value = await createToken(form.name.trim(), form.days)
    form.name = ''
    await refresh()
  } catch {
    // the api interceptor shows the server's reason (limit reached, no access)
  } finally {
    creating.value = false
  }
}

async function onRevoke(t: ConnectorToken) {
  const ok = await dialog.confirm({
    title: t.kind === 'oauth' ? 'Disconnect this client?' : 'Revoke this token?',
    message: `"${t.name}" will stop working immediately. This cannot be undone.`,
    confirmLabel: t.kind === 'oauth' ? 'Disconnect' : 'Revoke',
    tone: 'danger',
  })
  if (!ok) return
  revokingId.value = t.id
  try {
    await revokeToken(t.id)
    if (fresh.value?.id === t.id) fresh.value = null
    notifs.info(t.kind === 'oauth' ? 'Client disconnected' : 'Token revoked')
    await refresh()
  } catch {
    // the api interceptor toasts
  } finally {
    revokingId.value = null
  }
}

onMounted(async () => {
  try {
    info.value = await getConnectorInfo()
    if (info.value.default_days) form.days = info.value.default_days
  } catch {
    // keep the defaults
  }
  await refresh()
})
</script>

<style scoped>
.connectors-view {
  padding: 1.5rem 2rem;
  display: flex;
  flex-direction: column;
  gap: 1.5rem;
  max-width: 960px;
}
.page-header h1 { font-size: 1.5rem; font-weight: 700; color: #111827; }
.subtitle { color: #6b7280; line-height: 1.6; max-width: 680px; margin-top: 0.4rem; }

.card {
  background: #fff;
  border: 1px solid #e5e7eb;
  border-radius: 8px;
  padding: 1.25rem 1.5rem;
}
.card h2 { font-size: 1.05rem; font-weight: 600; color: #374151; margin-bottom: 0.9rem; }

.url-row, .cmd-row { display: flex; gap: 0.6rem; align-items: flex-start; margin: 0.4rem 0 0.8rem; }
.url {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  background: #f3f4f6;
  border-radius: 6px;
  padding: 0.45rem 0.7rem;
  font-size: 0.9rem;
  word-break: break-all;
}
.url.secret { background: #ecfdf5; border: 1px solid #a7f3d0; }
.cmd {
  flex: 1;
  margin: 0;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 0.8rem;
  background: #111827;
  color: #e5e7eb;
  border-radius: 6px;
  padding: 0.6rem 0.8rem;
  white-space: pre-wrap;
  word-break: break-all;
}
.steps { padding-left: 1.2rem; line-height: 1.8; color: #374151; }
.note { line-height: 1.55; max-width: 720px; margin: 0.4rem 0; }
.warn { color: #b45309; margin-top: 0.4rem; }

.add-form { display: flex; flex-wrap: wrap; gap: 1rem; align-items: flex-end; margin-top: 0.8rem; }
.field { display: flex; flex-direction: column; gap: 0.3rem; min-width: 140px; }
.field.grow { flex: 1; min-width: 240px; }
.field label { font-size: 0.8rem; font-weight: 600; color: #4b5563; }
.field input, .field select {
  padding: 0.5rem 0.6rem;
  border: 1px solid #d1d5db;
  border-radius: 6px;
  font-size: 0.9rem;
}
.field input:focus, .field select:focus { outline: none; border-color: #3b82f6; }

.fresh {
  margin-top: 1.1rem;
  padding: 1rem 1.1rem;
  border: 1px solid #a7f3d0;
  background: #f0fdf4;
  border-radius: 8px;
}

.btn {
  border: 1px solid #d1d5db;
  background: #fff;
  color: #374151;
  border-radius: 6px;
  padding: 0.5rem 1rem;
  font-size: 0.85rem;
  cursor: pointer;
  transition: background 0.15s, border-color 0.15s;
  white-space: nowrap;
}
.btn:hover:not(:disabled) { background: #f9fafb; }
.btn:disabled { opacity: 0.6; cursor: default; }
.btn.primary { background: #3b82f6; border-color: #3b82f6; color: #fff; }
.btn.primary:hover:not(:disabled) { background: #2563eb; }
.btn.small { padding: 0.3rem 0.7rem; font-size: 0.78rem; }
.btn.danger { color: #ef4444; border-color: #fecaca; }
.btn.danger:hover:not(:disabled) { background: #fef2f2; }

.keys-table { width: 100%; border-collapse: collapse; font-size: 0.86rem; }
.keys-table th {
  text-align: left;
  font-weight: 600;
  color: #6b7280;
  font-size: 0.75rem;
  text-transform: uppercase;
  padding: 0.5rem 0.6rem;
  border-bottom: 1px solid #e5e7eb;
}
.keys-table td { padding: 0.6rem; border-bottom: 1px solid #f3f4f6; color: #374151; }
.keys-table code { background: #f3f4f6; padding: 0.1rem 0.35rem; border-radius: 4px; }
.keys-table tr.dead td { color: #9ca3af; }
.badge { font-size: 0.75rem; background: #f3f4f6; border-radius: 4px; padding: 0.1rem 0.4rem; }
.actions { display: flex; gap: 0.4rem; }
.muted { color: #6b7280; font-size: 0.9rem; }
.table-scroll { overflow-x: auto; }
</style>
