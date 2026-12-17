<template>
  <div class="consent-view">
    <div class="consent-card" role="main">
      <p v-if="loading" class="muted">Checking the request…</p>

      <template v-else-if="error">
        <h1>Cannot connect</h1>
        <p class="error">{{ error }}</p>
        <p class="muted">
          Remove the connector in the client and add it again. If this keeps happening, manage
          your connections on <router-link to="/settings/connectors">Claude connector</router-link>.
        </p>
      </template>

      <template v-else-if="details">
        <h1>Connect {{ details.client_name }} to AdvanDEB?</h1>
        <p class="lead">
          <strong>{{ details.client_name }}</strong> is asking for access to AdvanDEB as
          <strong>{{ details.account }}</strong>. You will be returned to
          <code>{{ details.redirect_host }}</code>.
        </p>
        <ul class="scopes">
          <li v-for="s in details.scopes" :key="s.scope">{{ s.description }}</li>
        </ul>
        <p class="muted small">
          It keeps access until you disconnect it on the Claude connector page, or until your
          sessions end. Only approve if you started this from your own Claude app.
        </p>
        <div class="buttons">
          <button class="btn" :disabled="submitting" @click="decide(false)">Deny</button>
          <button class="btn primary" :disabled="submitting" @click="decide(true)">
            {{ submitting ? 'Connecting…' : 'Approve' }}
          </button>
        </div>
      </template>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import { apiErrorMessage } from '@/utils/api'
import {
  getConsentDetails,
  submitConsent,
  type AuthorizationParams,
  type ConsentDetails,
} from '@/utils/connectorsApi'

const KEYS = [
  'client_id', 'redirect_uri', 'response_type', 'state', 'scope',
  'code_challenge', 'code_challenge_method', 'resource',
] as const

const route = useRoute()
const loading = ref(true)
const submitting = ref(false)
const error = ref('')
const details = ref<ConsentDetails | null>(null)

function params(): AuthorizationParams {
  const out: AuthorizationParams = {}
  for (const k of KEYS) {
    const v = route.query[k]
    if (typeof v === 'string') out[k] = v
  }
  return out
}

async function decide(approve: boolean) {
  submitting.value = true
  try {
    // A full navigation: the client's callback is another site, or a local
    // port that Claude Code is listening on.
    window.location.assign(await submitConsent(params(), approve))
  } catch (err) {
    error.value = apiErrorMessage(err, 'The request could not be completed.')
    submitting.value = false
  }
}

onMounted(async () => {
  try {
    details.value = await getConsentDetails(params())
  } catch (err) {
    error.value = apiErrorMessage(err, 'This connection request is not valid.')
  } finally {
    loading.value = false
  }
})
</script>

<style scoped>
.consent-view {
  min-height: 70vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 2rem 1rem;
}
.consent-card {
  background: #fff;
  border: 1px solid #e5e7eb;
  border-radius: 10px;
  padding: 2rem 2.25rem;
  width: min(520px, 100%);
  display: flex;
  flex-direction: column;
  gap: 0.9rem;
}
h1 { font-size: 1.3rem; font-weight: 700; color: #111827; }
.lead { color: #374151; line-height: 1.6; }
.lead code { background: #f3f4f6; padding: 0.1rem 0.35rem; border-radius: 4px; }
.scopes { padding-left: 1.2rem; color: #374151; line-height: 1.6; }
.muted { color: #6b7280; line-height: 1.55; }
.small { font-size: 0.85rem; }
.error { color: #b91c1c; }
.buttons { display: flex; justify-content: flex-end; gap: 0.6rem; margin-top: 0.4rem; }
.btn {
  border: 1px solid #d1d5db;
  background: #fff;
  color: #374151;
  border-radius: 6px;
  padding: 0.55rem 1.2rem;
  font-size: 0.9rem;
  cursor: pointer;
}
.btn:hover:not(:disabled) { background: #f9fafb; }
.btn:disabled { opacity: 0.6; cursor: default; }
.btn.primary { background: #3b82f6; border-color: #3b82f6; color: #fff; }
.btn.primary:hover:not(:disabled) { background: #2563eb; }
</style>
