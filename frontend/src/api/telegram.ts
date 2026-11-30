import api from './client';
import { getAuth } from '../auth';

export type TelegramRequest = {
  telegram_user_id: number;
  username: string | null;
  first_name: string | null;
  last_name: string | null;
  row_version: number;
  requested_at: string | null;
  introduction_text: string | null;
  suggested_email: string;
};

export type ExistingDiscoveryCandidate = {
  email_display: string;
  binding_count: number;
  node_names: string[];
};

export type TelegramAppeal = {
  appeal_id: number;
  telegram_user_id: number;
  customer_id: number;
  email_display: string;
  body: string;
  status: 'open' | 'handled' | 'rejected';
  row_version: number;
  created_at: string;
  updated_at: string;
};

export type TelegramSupportRequest = {
  support_request_id: number;
  telegram_user_id: number;
  customer_id: number;
  email_display: string;
  category: 'link' | 'connection' | 'device' | 'directions' | 'other';
  body: string;
  status: 'open' | 'read' | 'resolved';
  row_version: number;
  created_at: string;
  updated_at: string;
  admin_response: string | null;
};

export type ProvisioningJob = {
  job_id: number;
  customer_id: number;
  customer_email: string;
  trigger: string;
  status: string;
  row_version: number;
  attempt_count: number;
  created_at: string;
  finished_at: string | null;
  attempts: Array<{ node_id: number; node_name: string; status: string; error_code: string | null; error_summary: string | null; attempt_count: number; next_attempt_at: string | null }>;
};

export type ProvisioningJobPage = {
  items: ProvisioningJob[];
  total: number;
  can_clear_history: boolean;
};

export type BlockedIdentity = { telegram_user_id: number; username: string | null; first_name: string | null; row_version: number; blocked_at: string | null; decision_reason: string | null; };

export type TelegramCustomer = {
  customer_id: number;
  email_display: string;
  origin: string;
  status: string;
  row_version: number;
  telegram_user_id: number | null;
  telegram_username: string | null;
  telegram_first_name: string | null;
  telegram_last_name: string | null;
  node_count: number;
  nodes_active: number;
  nodes_suspended: number;
  nodes_available: number;
  nodes_problem: number;
  lifetime_bytes: number | null;
  traffic_observed_at: string | null;
  application_introduction: string | null;
  created_at: string;
  updated_at: string;
};

export type CustomerRepairProblem = {
  code: string;
  node_name?: string | null;
  job_id?: number;
  status?: string;
  target_id?: number;
  operation_id?: number;
};

export type CustomerRepairResult = { fixed: string[]; problems: CustomerRepairProblem[] };

export type CustomerNode = {
  node_id: number;
  node_name: string;
  state: string;
  binding_id: number | null;
  desired_enabled: boolean | null;
  management_state: string | null;
  add_blocked_reason?: string | null;
};

export type CustomerTraffic = {
  customer_id: number;
  lifetime_bytes: number;
  last_observed_bytes: number;
  last_observed_at: string;
};

export type TelegramTransportStatus = {
  mode: 'direct' | 'local_proxy';
  row_version: number;
  configured: boolean;
  reachable: boolean;
  proxy_host: string | null;
  proxy_port: number | null;
  updated_by: string;
  updated_at: string;
};

export type TelegramBotConfigurationStatus = {
  configured: boolean;
  token_suffix: string | null;
  row_version: number;
  updated_by: string;
  updated_at: string;
  source: 'panel' | 'environment' | 'none';
};

export type TelegramAdminDashboard = {
  pending_requests: number; active_customers: number; suspended_customers: number;
  lifecycle_attention: number; provisioning_attention: number; open_appeals: number;
  open_support_requests: number; open_drift_findings: number; scheduled_lifecycle_actions: number;
};

export type CustomerTimelineEvent = { event_type: string; entity_type: string; entity_id: string; created_at: string; actor_type: string | null; actor_id: string | null; status: string | null; };
export type CustomerTag = { customer_id: number; tag: string; };
export type LifecycleSchedule = { schedule_id: number; customer_id: number; customer_email: string; operation_type: 'suspend' | 'delete'; expected_customer_version: number; target_snapshot_digest: string; execute_not_before: string; status: string; row_version: number; operation_id: number | null; created_at: string; };
export type DriftFinding = { finding_id: number; kind: 'binding_missing' | 'binding_conflict' | 'orphan_remote'; customer_id: number | null; customer_email: string | null; node_id: number; node_name: string; remote_email: string; remote_client_id: string; remote_sub_id: string; status: string; row_version: number; last_seen_at: string; };
export type BulkLifecyclePreview = {
  operation_type: 'suspend' | 'resume' | 'delete'; target_snapshot_digest: string;
  items: Array<{ customer_id: number; customer_email: string; expected_customer_version: number; target_snapshot_digest: string; target_count: number; blocked_binding_ids: number[] }>;
};

export type CustomerOperationAttempt = {
  binding_id: number;
  node_id: number;
  node_name: string;
  action: string;
  status: string;
  error_code: string | null;
  error_summary: string | null;
  attempt_count: number;
};

export type CustomerOperation = {
  operation_id: number;
  dismissed?: boolean;
  customer_id: number;
  customer_email: string;
  operation_type: string;
  status: string;
  row_version: number;
  target_snapshot_digest: string;
  created_at: string;
  finished_at: string | null;
  attempts: CustomerOperationAttempt[];
};

export type TelegramHistoryOverview = { jobs: { total: number; terminal: number; needs_attention?: number; clearable?: number }; operations: { total: number; terminal: number; needs_attention: number; clearable?: number }; drift: { open: number; ignored: number; resolved: number; adopted: number; clearable?: number }; missing_bindings: { missing: number; conflict: number }; audit: { total: number }; can_clear?: boolean };
export type TelegramHistoryBinding = { binding_id: number; customer_id: number; customer_email: string; node_id: number; node_name: string; management_state: string; desired_enabled: boolean | null };
export type TelegramHistoryAudit = { id: number; event_type: string; actor_type: string; actor_id: string | null; entity_type: string; entity_id: string; created_at: string };

export type CustomerOperationPreview = {
  customer_id: number;
  operation_type: 'suspend' | 'resume' | 'delete' | 'suspend_node' | 'resume_node';
  expected_customer_version: number;
  target_snapshot_digest: string;
  targets: Array<{ binding_id: number; node_id: number; node_name: string; action: string; previous_enabled: boolean | null }>;
  blocked_binding_ids: number[];
};

export const newIdempotencyKey = (): string => {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') return crypto.randomUUID();
  return `tg-${Date.now()}-${Math.random().toString(36).slice(2)}`;
};

export async function listTelegramRequests(signal?: AbortSignal): Promise<TelegramRequest[]> {
  const response = await api.get('/v1/telegram/requests', { auth: getAuth(), signal });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function listBlockedTelegramIdentities(signal?: AbortSignal): Promise<BlockedIdentity[]> {
  const response = await api.get('/v1/telegram/identities/blocked', { auth: getAuth(), signal });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getTelegramTransport(signal?: AbortSignal): Promise<TelegramTransportStatus> {
  const response = await api.get('/v1/telegram/transport', { auth: getAuth(), signal });
  return response.data?.transport as TelegramTransportStatus;
}

export async function getTelegramBotConfiguration(signal?: AbortSignal): Promise<TelegramBotConfigurationStatus> {
  const response = await api.get('/v1/telegram/bot-configuration', { auth: getAuth(), signal });
  return response.data?.configuration as TelegramBotConfigurationStatus;
}

export async function setTelegramBotConfiguration(configuration: TelegramBotConfigurationStatus, botToken: string): Promise<TelegramBotConfigurationStatus> {
  const response = await api.put('/v1/telegram/bot-configuration', {
    bot_token: botToken, expected_row_version: configuration.row_version,
  }, { auth: getAuth() });
  return response.data?.configuration as TelegramBotConfigurationStatus;
}

export async function clearTelegramBotConfiguration(configuration: TelegramBotConfigurationStatus): Promise<TelegramBotConfigurationStatus> {
  const response = await api.delete('/v1/telegram/bot-configuration', {
    auth: getAuth(), params: { expected_row_version: configuration.row_version },
  });
  return response.data?.configuration as TelegramBotConfigurationStatus;
}

export async function setTelegramTransport(
  transport: TelegramTransportStatus,
  mode: TelegramTransportStatus['mode'],
  proxy?: { host: string; port: number },
): Promise<TelegramTransportStatus> {
  const response = await api.put(
    '/v1/telegram/transport',
    {
      mode,
      expected_row_version: transport.row_version,
      ...(mode === 'local_proxy' && proxy ? { proxy_host: proxy.host, proxy_port: proxy.port } : {}),
    },
    { auth: getAuth() },
  );
  return response.data?.transport as TelegramTransportStatus;
}

export async function approveTelegramRequest(request: TelegramRequest, emailDisplay: string): Promise<void> {
  await api.post(
    `/v1/telegram/requests/${request.telegram_user_id}/approve-new`,
    { expected_identity_version: request.row_version, email_display: emailDisplay, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function discoverExistingTelegramCustomer(request: TelegramRequest, emailDisplay: string): Promise<ExistingDiscoveryCandidate> {
  const response = await api.post(
    `/v1/telegram/requests/${request.telegram_user_id}/discover-existing`,
    { expected_identity_version: request.row_version, email_display: emailDisplay },
    { auth: getAuth() },
  );
  return response.data?.candidate as ExistingDiscoveryCandidate;
}

export async function adoptExistingTelegramCustomer(request: TelegramRequest, emailDisplay: string): Promise<void> {
  await api.post(
    `/v1/telegram/requests/${request.telegram_user_id}/adopt-existing`,
    { expected_identity_version: request.row_version, email_display: emailDisplay, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function deferExistingTelegramCustomer(request: TelegramRequest, emailDisplay: string): Promise<void> {
  await api.post(
    `/v1/telegram/requests/${request.telegram_user_id}/defer-existing`,
    { expected_identity_version: request.row_version, email_display: emailDisplay, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function rejectTelegramRequest(request: TelegramRequest): Promise<void> {
  await api.post(`/v1/telegram/requests/${request.telegram_user_id}/reject`, {
    expected_identity_version: request.row_version, idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}

export async function blockTelegramRequest(request: TelegramRequest): Promise<void> {
  await api.post(`/v1/telegram/identities/${request.telegram_user_id}/block`, {
    expected_identity_version: request.row_version, idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}

export async function unblockTelegramIdentity(identity: BlockedIdentity): Promise<void> {
  await api.post(`/v1/telegram/identities/${identity.telegram_user_id}/unblock`, {
    expected_identity_version: identity.row_version, idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}

export async function listTelegramCustomers(query = '', refreshToken?: number, signal?: AbortSignal): Promise<TelegramCustomer[]> {
  const response = await api.get('/v1/telegram/customers', { auth: getAuth(), signal, params: { query, page_size: 100, ...(refreshToken ? { _refresh: refreshToken } : {}) } });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getCustomerNodes(customerId: number, refreshToken?: number, signal?: AbortSignal): Promise<CustomerNode[]> {
  const response = await api.get(`/v1/telegram/customers/${customerId}/nodes`, { auth: getAuth(), signal, params: refreshToken ? { _refresh: refreshToken } : undefined });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getCustomerTraffic(customerId: number, refreshToken?: number, signal?: AbortSignal): Promise<CustomerTraffic> {
  const response = await api.get(`/v1/telegram/customers/${customerId}/traffic`, { auth: getAuth(), signal, params: refreshToken ? { _refresh: refreshToken } : undefined });
  return response.data?.traffic as CustomerTraffic;
}

export async function getCustomerOperations(customerId: number, refreshToken?: number, signal?: AbortSignal): Promise<CustomerOperation[]> {
  const response = await api.get(`/v1/telegram/customers/${customerId}/operations`, { auth: getAuth(), signal, params: refreshToken ? { _refresh: refreshToken } : undefined });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getTelegramDashboard(signal?: AbortSignal): Promise<TelegramAdminDashboard> {
  const response = await api.get('/v1/telegram/dashboard', { auth: getAuth(), signal });
  return response.data?.dashboard as TelegramAdminDashboard;
}

export async function getTelegramAttention(signal?: AbortSignal): Promise<{ provisioning: ProvisioningJob[]; lifecycle: CustomerOperation[] }> {
  const response = await api.get('/v1/telegram/attention', { auth: getAuth(), signal });
  return {
    provisioning: Array.isArray(response.data?.provisioning) ? response.data.provisioning : [],
    lifecycle: Array.isArray(response.data?.lifecycle) ? response.data.lifecycle : [],
  };
}

export async function getCustomerTags(customerId: number, refreshToken?: number, signal?: AbortSignal): Promise<CustomerTag[]> {
  const response = await api.get(`/v1/telegram/customers/${customerId}/tags`, { auth: getAuth(), signal, params: refreshToken ? { _refresh: refreshToken } : undefined });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function setCustomerTags(customerId: number, tags: string[]): Promise<CustomerTag[]> {
  const response = await api.put(`/v1/telegram/customers/${customerId}/tags`, { tags }, { auth: getAuth() });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getCustomerTimeline(customerId: number, refreshToken?: number, signal?: AbortSignal): Promise<CustomerTimelineEvent[]> {
  const response = await api.get(`/v1/telegram/customers/${customerId}/timeline`, { auth: getAuth(), signal, params: refreshToken ? { _refresh: refreshToken } : undefined });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function listLifecycleSchedules(customerId?: number, signal?: AbortSignal): Promise<LifecycleSchedule[]> {
  const response = await api.get('/v1/telegram/lifecycle-schedules', { auth: getAuth(), signal, params: customerId ? { customer_id: customerId } : undefined });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function scheduleCustomerOperation(preview: CustomerOperationPreview, executeNotBefore: string): Promise<LifecycleSchedule> {
  const response = await api.post(`/v1/telegram/customers/${preview.customer_id}/lifecycle/schedule`, {
    operation_type: preview.operation_type,
    execute_not_before: executeNotBefore,
    expected_customer_version: preview.expected_customer_version,
    target_snapshot_digest: preview.target_snapshot_digest,
    idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
  return response.data?.schedule as LifecycleSchedule;
}

export async function cancelLifecycleSchedule(schedule: LifecycleSchedule): Promise<LifecycleSchedule> {
  const response = await api.post(`/v1/telegram/lifecycle-schedules/${schedule.schedule_id}/cancel`, {
    expected_row_version: schedule.row_version,
    reason: 'cancelled_from_panel',
  }, { auth: getAuth() });
  return response.data?.schedule as LifecycleSchedule;
}

export async function previewBulkCustomerOperations(customerIds: number[], operationType: BulkLifecyclePreview['operation_type']): Promise<BulkLifecyclePreview> {
  const response = await api.post('/v1/telegram/bulk-lifecycle/preview', {
    customer_ids: customerIds, operation_type: operationType,
  }, { auth: getAuth() });
  return response.data?.preview as BulkLifecyclePreview;
}

export async function queueBulkCustomerOperations(preview: BulkLifecyclePreview): Promise<void> {
  await api.post('/v1/telegram/bulk-lifecycle', {
    operation_type: preview.operation_type,
    target_snapshot_digest: preview.target_snapshot_digest,
    items: preview.items.map((item) => ({
      customer_id: item.customer_id,
      expected_customer_version: item.expected_customer_version,
      target_snapshot_digest: item.target_snapshot_digest,
    })),
    idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}

export async function listDriftFindings(signal?: AbortSignal): Promise<DriftFinding[]> {
  const response = await api.get('/v1/telegram/drift', { auth: getAuth(), signal });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function getTelegramHistoryOverview(signal?: AbortSignal): Promise<TelegramHistoryOverview> {
  const response = await api.get('/v1/telegram/history/overview', { auth: getAuth(), signal });
  return response.data as TelegramHistoryOverview;
}

export async function listTelegramHistoryOperations(limit = 25, offset = 0, signal?: AbortSignal, status = 'all'): Promise<{ items: CustomerOperation[]; total: number }> {
  const response = await api.get('/v1/telegram/history/operations', { auth: getAuth(), signal, params: { limit, offset, status } });
  return { items: Array.isArray(response.data?.items) ? response.data.items as CustomerOperation[] : [], total: Number(response.data?.total) || 0 };
}

export async function listTelegramHistoryDrift(status = 'all', limit = 100, offset = 0, signal?: AbortSignal): Promise<{ items: DriftFinding[]; total: number }> {
  const response = await api.get('/v1/telegram/history/drift', { auth: getAuth(), signal, params: { status, limit, offset } });
  return { items: Array.isArray(response.data?.items) ? response.data.items as DriftFinding[] : [], total: Number(response.data?.total) || 0 };
}

export async function listTelegramHistoryBindings(managementState?: 'missing' | 'conflict', limit = 25, offset = 0, signal?: AbortSignal): Promise<{ items: TelegramHistoryBinding[]; total: number }> {
  const response = await api.get('/v1/telegram/history/bindings', { auth: getAuth(), signal, params: { management_state: managementState, limit, offset } });
  return { items: Array.isArray(response.data?.items) ? response.data.items as TelegramHistoryBinding[] : [], total: Number(response.data?.total) || 0 };
}

export async function listTelegramHistoryAudit(limit = 25, offset = 0, signal?: AbortSignal, outcome = 'all'): Promise<{ items: TelegramHistoryAudit[]; total: number }> {
  const response = await api.get('/v1/telegram/history/audit', { auth: getAuth(), signal, params: { limit, offset, outcome } });
  return { items: Array.isArray(response.data?.items) ? response.data.items as TelegramHistoryAudit[] : [], total: Number(response.data?.total) || 0 };
}

export async function getTelegramHistoryClearCount(section: 'jobs' | 'operations' | 'drift' | 'bindings' | 'audit', nodeId?: number, mode = 'safe'): Promise<number> {
  const response = await api.get('/v1/telegram/history/clear-count', { auth: getAuth(), params: { section, node_id: nodeId, mode } });
  return Number(response.data?.deleted_count) || 0;
}

export async function listTelegramMissingBindingNodes(): Promise<Array<{ node_id: number; node_name: string }>> {
  const response = await api.get('/v1/telegram/history/binding-nodes', { auth: getAuth() });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function clearTelegramOperationHistory(mode = 'safe'): Promise<{ deleted_count: number; hidden_count: number }> {
  const response = await api.post('/v1/telegram/history/operations/clear', { idempotency_key: newIdempotencyKey(), mode }, { auth: getAuth() });
  return { deleted_count: Number(response.data?.deleted_count) || 0, hidden_count: Number(response.data?.hidden_count) || 0 };
}

export async function clearTelegramDriftHistory(mode = 'safe'): Promise<{ deleted_count: number; hidden_count: number }> {
  const response = await api.post('/v1/telegram/history/drift/clear', { idempotency_key: newIdempotencyKey(), mode }, { auth: getAuth() });
  return { deleted_count: Number(response.data?.deleted_count) || 0, hidden_count: Number(response.data?.hidden_count) || 0 };
}

export async function forgetTelegramMissingBindings(nodeId?: number): Promise<number> {
  const response = await api.post('/v1/telegram/history/bindings/forget', { node_id: nodeId ?? null, idempotency_key: newIdempotencyKey() }, { auth: getAuth() });
  return Number(response.data?.forgotten) || 0;
}

export async function scanDrift(): Promise<void> {
  await api.post('/v1/telegram/drift/scan', {}, { auth: getAuth() });
}

export async function ignoreDriftFinding(finding: DriftFinding): Promise<DriftFinding> {
  const response = await api.post(`/v1/telegram/drift/${finding.finding_id}/resolve`, {
    expected_row_version: finding.row_version, status: 'ignored',
  }, { auth: getAuth() });
  return response.data?.item as DriftFinding;
}

export async function adoptDriftFinding(finding: DriftFinding): Promise<DriftFinding> {
  const response = await api.post(`/v1/telegram/drift/${finding.finding_id}/adopt`, {
    expected_row_version: finding.row_version,
  }, { auth: getAuth() });
  return response.data?.item as DriftFinding;
}

export async function previewCustomerOperation(customerId: number, operationType: CustomerOperationPreview['operation_type']): Promise<CustomerOperationPreview> {
  const response = await api.post(
    `/v1/telegram/customers/${customerId}/lifecycle/preview`,
    { operation_type: operationType },
    { auth: getAuth() },
  );
  return response.data?.preview as CustomerOperationPreview;
}

export async function queueCustomerOperation(preview: CustomerOperationPreview): Promise<void> {
  await api.post(
    `/v1/telegram/customers/${preview.customer_id}/lifecycle`,
    {
      operation_type: preview.operation_type,
      expected_customer_version: preview.expected_customer_version,
      target_snapshot_digest: preview.target_snapshot_digest,
      idempotency_key: newIdempotencyKey(),
    },
    { auth: getAuth() },
  );
}

export async function repairCustomer(customerId: number): Promise<CustomerRepairResult> {
  const response = await api.post(`/v1/telegram/customers/${customerId}/repair`, {}, { auth: getAuth() });
  return response.data as CustomerRepairResult;
}

export async function addCustomerNode(customer: TelegramCustomer, nodeId: number, notify = true): Promise<void> {
  await api.post(
    `/v1/telegram/customers/${customer.customer_id}/nodes/${nodeId}/add`,
    { expected_customer_version: customer.row_version, idempotency_key: newIdempotencyKey(), notify },
    { auth: getAuth() },
  );
}

export async function previewCustomerNodeOperation(
  customerId: number,
  nodeId: number,
  operationType: 'suspend_node' | 'resume_node',
): Promise<CustomerOperationPreview> {
  const response = await api.post(
    `/v1/telegram/customers/${customerId}/nodes/${nodeId}/operation/preview`,
    { operation_type: operationType },
    { auth: getAuth() },
  );
  return response.data?.preview as CustomerOperationPreview;
}

export async function queueCustomerNodeOperation(preview: CustomerOperationPreview, nodeId: number): Promise<void> {
  await api.post(
    `/v1/telegram/customers/${preview.customer_id}/nodes/${nodeId}/operation`,
    {
      operation_type: preview.operation_type,
      expected_customer_version: preview.expected_customer_version,
      target_snapshot_digest: preview.target_snapshot_digest,
      idempotency_key: newIdempotencyKey(),
    },
    { auth: getAuth() },
  );
}

export async function retryCustomerOperation(operation: CustomerOperation): Promise<void> {
  await api.post(
    `/v1/telegram/customer-operations/${operation.operation_id}/reconcile`,
    { expected_operation_version: operation.row_version, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function listTelegramJobsPage(limit = 100, offset = 0, signal?: AbortSignal, status = 'all'): Promise<ProvisioningJobPage> {
  const response = await api.get('/v1/telegram/jobs', { auth: getAuth(), signal, params: { limit, offset, status } });
  return {
    items: Array.isArray(response.data?.items) ? response.data.items : [],
    total: Number.isInteger(response.data?.total) && response.data.total >= 0 ? response.data.total : 0,
    can_clear_history: response.data?.can_clear_history === true,
  };
}

export async function clearTelegramJobHistory(mode = 'safe'): Promise<{ deleted_count: number; hidden_count: number }> {
  const response = await api.post(
    '/v1/telegram/jobs/history/clear',
    { idempotency_key: newIdempotencyKey(), mode },
    { auth: getAuth() },
  );
  return { deleted_count: Number(response.data?.deleted_count) || 0, hidden_count: Number(response.data?.hidden_count) || 0 };
}

export async function clearTelegramAuditHistory(): Promise<{ deleted_count: number; hidden_count: number }> {
  const response = await api.post('/v1/telegram/history/audit/clear', { idempotency_key: newIdempotencyKey() }, { auth: getAuth() });
  return { deleted_count: Number(response.data?.deleted_count) || 0, hidden_count: 0 };
}

export async function reconcileTelegramJob(job: ProvisioningJob): Promise<void> {
  await api.post(
    `/v1/telegram/jobs/${job.job_id}/reconcile`,
    { expected_job_version: job.row_version, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function dismissTelegramJob(job: ProvisioningJob): Promise<void> {
  await api.post(
    `/v1/telegram/jobs/${job.job_id}/dismiss`,
    { expected_job_version: job.row_version, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function dismissCustomerOperation(operation: CustomerOperation): Promise<void> {
  await api.post(
    `/v1/telegram/customer-operations/${operation.operation_id}/dismiss`,
    { expected_operation_version: operation.row_version, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function listTelegramAppeals(signal?: AbortSignal): Promise<TelegramAppeal[]> {
  const response = await api.get('/v1/telegram/appeals', { auth: getAuth(), signal, params: { status: 'open' } });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function resolveTelegramAppeal(appeal: TelegramAppeal, status: 'handled' | 'rejected'): Promise<void> {
  await api.post(
    `/v1/telegram/appeals/${appeal.appeal_id}/resolve`,
    { status, expected_row_version: appeal.row_version, idempotency_key: newIdempotencyKey() },
    { auth: getAuth() },
  );
}

export async function listTelegramSupportRequests(status: 'open' | 'read' | 'resolved' | 'all', signal?: AbortSignal): Promise<TelegramSupportRequest[]> {
  const response = await api.get('/v1/telegram/support', { auth: getAuth(), signal, params: { status, limit: 100 } });
  return Array.isArray(response.data?.items) ? response.data.items : [];
}

export async function resolveTelegramSupportRequest(request: TelegramSupportRequest, response: string): Promise<void> {
  await api.post(`/v1/telegram/support/${request.support_request_id}/resolve`, {
    expected_row_version: request.row_version,
    response,
    idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}

export async function queueTelegramCustomerMessage(customerId: number, body: string): Promise<void> {
  await api.post(`/v1/telegram/customers/${customerId}/message`, {
    body,
    idempotency_key: newIdempotencyKey(),
  }, { auth: getAuth() });
}
