/**
 * The MCP connector: connector tokens (/api/connectors) and the consent step
 * of its OAuth flow (/api/oauth/consent).
 *
 * A personal token's plaintext comes back once, from createToken; listings
 * only ever carry its hint (`adbk_pat_AbCd…`).
 */
import api from './api'

export interface ConnectorInfo {
  enabled: boolean
  mcp_url: string
  default_days: number
  max_days: number
  max_tokens: number
  rate_limit_per_minute: number
}

export interface ConnectorToken {
  id: string
  kind: 'personal' | 'oauth'
  name: string
  client_id: string | null
  token_hint: string
  scopes: string[]
  created_at: string | null
  expires_at: string | null
  last_used_at: string | null
  use_count: number
  revoked_at: string | null
  status: 'active' | 'expired' | 'revoked'
}

export interface CreatedToken extends ConnectorToken {
  token: string
}

export interface ConsentDetails {
  client_id: string
  client_name: string
  redirect_host: string
  scopes: { scope: string; description: string }[]
  account: string
}

/** The OAuth authorization request, as it arrives on /connect/authorize. */
export type AuthorizationParams = Record<string, string>

const BASE = '/connectors'

export async function getConnectorInfo(): Promise<ConnectorInfo> {
  const { data } = await api.get<ConnectorInfo>(`${BASE}/info`)
  return data
}

export async function listTokens(): Promise<ConnectorToken[]> {
  const { data } = await api.get<ConnectorToken[]>(`${BASE}/tokens`)
  return data
}

export async function createToken(name: string, expiresInDays: number): Promise<CreatedToken> {
  const { data } = await api.post<CreatedToken>(`${BASE}/tokens`, {
    name,
    expires_in_days: expiresInDays,
  })
  return data
}

export async function revokeToken(id: string): Promise<void> {
  await api.delete(`${BASE}/tokens/${id}`)
}

export async function getConsentDetails(params: AuthorizationParams): Promise<ConsentDetails> {
  const { data } = await api.get<ConsentDetails>('/oauth/consent', { params, skipErrorToast: true })
  return data
}

/** Approve or deny; returns the URL to send the browser back to the client. */
export async function submitConsent(params: AuthorizationParams, approve: boolean): Promise<string> {
  const { data } = await api.post<{ redirect_to: string }>(
    '/oauth/consent',
    { ...params, approve },
    { skipErrorToast: true },
  )
  return data.redirect_to
}
