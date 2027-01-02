import type {
  GedcomImportResponse,
  Gender,
  HealthResponse,
  ParentChild,
  UnknownParentSlot,
  Person,
  PersonBundle,
  PersonSourceItem,
  RelationType,
  SourceRecord,
  SourceType,
  TreeMeta,
  TreeSnapshot,
  TrashItem,
  QuarantinedTrashItem,
  UnionRecord,
  UnionStatus,
  VersionResponse,
} from '../types/family';
import { translateBackendError } from '../utils/hungarian';

export interface B2Settings {
  enabled: boolean;
  bucket_name: string;
  prefix: string;
  key_id: string;
  application_key_set: boolean;
  configured: boolean;
  connected: boolean;
  workspace_revision: string;
  credential_cleanup_pending?: boolean;
}

export interface B2Backup {
  file_name: string;
  file_id: string;
  bucket_id: string;
  size: number;
  uploaded_at: number;
}

export class ApiError extends Error {
  status: number;
  code: string;
  hint?: string;

  constructor(message: string, status: number, code = 'api_error', hint?: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.hint = hint;
  }
}

async function parseErrorResponse(res: Response): Promise<ApiError> {
  const contentType = res.headers.get('content-type') || '';
  const isJson = contentType.includes('application/json');
  const data = isJson ? await res.json().catch(() => null) : null;
  const rawMsg = data?.error?.message || res.statusText;
  const msg = translateBackendError(rawMsg, res.status);
  const code = typeof data?.error?.code === 'string' ? data.error.code : 'HTTP_ERROR';
  const hint =
    typeof data?.error?.hint === 'string' && data.error.hint.trim()
      ? translateBackendError(data.error.hint)
      : undefined;
  return new ApiError(msg, res.status, code, hint);
}

async function assertApiCompatibility(readOnly = false): Promise<void> {
  const operationLabel = readOnly ? 'adatlekérés' : 'módosítás';
  let versionResponse: Response;
  try {
    versionResponse = await fetch('/api/version', { cache: 'no-store' });
  } catch {
    throw new ApiError(
      `A háttérprogram verziója nem ellenőrizhető; az adatvédelmi és kompatibilitási biztonság érdekében az ${operationLabel} leállt.`,
      0,
      'BACKEND_VERSION_UNAVAILABLE',
    );
  }
  if (!versionResponse.ok) {
    throw new ApiError(
      `A háttérprogram verziója nem ellenőrizhető; az ${operationLabel} leállt.`,
      versionResponse.status,
      'BACKEND_VERSION_UNAVAILABLE',
    );
  }
  const versionData = await versionResponse.json().catch(() => null);
  if (
    !versionData ||
    versionData.api_contract_version !== __API_CONTRACT_VERSION__
  ) {
    throw new ApiError(
      'Nem kompatibilis háttérprogram. A művelet nem került elküldésre.',
      409,
      'INCOMPATIBLE_API_CONTRACT',
    );
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  // All workspace data requests must fail closed against an incompatible
  // backend, not only writes. Version and health are the bootstrap endpoints.
  if (path !== '/api/version' && path !== '/api/health') {
    await assertApiCompatibility((init?.method ?? 'GET').toUpperCase() === 'GET');
  }

  let res: Response;
  try {
    res = await fetch(path, init);
  } catch (err) {
    throw new ApiError(
      translateBackendError(err),
      0,
      'NETWORK_ERROR',
      'Ellenőrizd, hogy fut-e a helyi háttérprogram, majd próbáld meg újra.',
    );
  }

  if (!res.ok) {
    throw await parseErrorResponse(res);
  }

  if (res.status === 204) {
    return undefined as T;
  }

  const contentType = res.headers.get('content-type') || '';
  const isJson = contentType.includes('application/json');
  const data = isJson ? await res.json().catch(() => null) : null;
  if (isJson && data === null) {
    throw new ApiError(
      'A háttérprogram válasza nem értelmezhető.',
      res.status,
      'INVALID_RESPONSE',
    );
  }
  return data as T;
}

export const familyApi = {
  health(): Promise<HealthResponse> {
    return request<HealthResponse>('/api/health');
  },

  version(): Promise<VersionResponse> {
    return request<VersionResponse>('/api/version');
  },

  getB2Settings(): Promise<B2Settings> {
    return request<B2Settings>('/api/storage/b2');
  },

  saveB2Settings(payload: {
    enabled: boolean;
    bucket_name: string;
    prefix: string;
    key_id: string;
    application_key: string;
  }): Promise<B2Settings> {
    return request<B2Settings>('/api/storage/b2', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  testB2Connection(): Promise<B2Settings> {
    return request<B2Settings>('/api/storage/b2/test', { method: 'POST' });
  },

  listB2Backups(): Promise<{ backups: B2Backup[] }> {
    return request<{ backups: B2Backup[] }>('/api/storage/b2/backups');
  },

  createB2Backup(settings: B2Settings, workspaceRevision: string): Promise<{ backup: B2Backup }> {
    return request<{ backup: B2Backup }>('/api/storage/b2/backups', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        bucket_name: settings.bucket_name,
        prefix: settings.prefix,
        key_id: settings.key_id,
        workspace_revision: workspaceRevision,
      }),
    });
  },

  restoreB2Backup(
    backup: B2Backup,
  ): Promise<{ meta: TreeMeta; tree: TreeSnapshot; warning?: string | null }> {
    return request<{ meta: TreeMeta; tree: TreeSnapshot; warning?: string | null }>('/api/storage/b2/restore', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ file_name: backup.file_name, file_id: backup.file_id, bucket_id: backup.bucket_id }),
    });
  },

  disconnectB2(): Promise<{ disconnected: boolean }> {
    return request<{ disconnected: boolean }>('/api/storage/b2', { method: 'DELETE' });
  },

  getTree(search = ''): Promise<TreeSnapshot> {
    const qs = search.trim() ? `?search=${encodeURIComponent(search.trim())}` : '';
    return request<TreeSnapshot>(`/api/tree${qs}`);
  },

  renameTree(treeName: string): Promise<{ meta: TreeMeta }> {
    return request<{ meta: TreeMeta }>('/api/tree/meta', {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tree_name: treeName }),
    });
  },

  getPersonBundle(personId: string): Promise<PersonBundle> {
    return request<PersonBundle>(`/api/persons/${encodeURIComponent(personId)}`);
  },

  createPerson(payload: {
    full_name: string;
    birth_name?: string;
    gender?: Gender;
    birth_date?: string;
    death_date?: string;
    is_living?: boolean;
    notes?: string;
  }): Promise<{ person: Person }> {
    return request<{ person: Person }>('/api/persons', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  updatePerson(
    personId: string,
    payload: Partial<{
      full_name: string;
      birth_name: string;
      gender: Gender;
      birth_date: string;
      death_date: string;
      is_living: boolean;
      notes: string;
    }>,
  ): Promise<{ person: Person }> {
    return request<{ person: Person }>(`/api/persons/${encodeURIComponent(personId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  deletePerson(personId: string): Promise<{ deleted: Person }> {
    return request<{ deleted: Person }>(`/api/persons/${encodeURIComponent(personId)}`, {
      method: 'DELETE',
    });
  },

  uploadAvatar(personId: string, file: File): Promise<{ person: Person }> {
    const form = new FormData();
    form.append('file', file);
    return request<{ person: Person }>(`/api/persons/${encodeURIComponent(personId)}/avatar`, {
      method: 'POST',
      body: form,
    });
  },

  removeAvatar(personId: string): Promise<{ person: Person }> {
    return request<{ person: Person }>(`/api/persons/${encodeURIComponent(personId)}/avatar`, {
      method: 'DELETE',
    });
  },

  quickAddParent(
    childId: string,
    payload: {
      full_name: string;
      birth_name?: string;
      gender?: Gender;
      birth_date?: string;
      death_date?: string;
      is_living?: boolean;
      relation_type?: RelationType;
    },
  ): Promise<{ person: Person }> {
    return request<{ person: Person }>(
      `/api/persons/${encodeURIComponent(childId)}/quick-parent`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
  },

  quickAddChild(
    parentId: string,
    payload: {
      full_name: string;
      birth_name?: string;
      gender?: Gender;
      birth_date?: string;
      death_date?: string;
      is_living?: boolean;
      relation_type?: RelationType;
      union_id?: string | null;
      link_both_partners?: boolean;
    },
  ): Promise<{ person: Person }> {
    return request<{ person: Person }>(
      `/api/persons/${encodeURIComponent(parentId)}/quick-child`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
  },

  quickAddPartner(
    personId: string,
    payload: {
      full_name: string;
      birth_name?: string;
      gender?: Gender;
      birth_date?: string;
      death_date?: string;
      is_living?: boolean;
      status?: UnionStatus;
      start_date?: string;
      end_date?: string;
    },
  ): Promise<{ person: Person; union: UnionRecord }> {
    return request<{ person: Person; union: UnionRecord }>(
      `/api/persons/${encodeURIComponent(personId)}/quick-partner`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
  },

  createUnion(payload: {
    partner1_id: string;
    partner2_id?: string | null;
    status?: UnionStatus;
    start_date?: string;
    end_date?: string;
    notes?: string;
  }): Promise<{ union: UnionRecord }> {
    return request<{ union: UnionRecord }>('/api/unions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  updateUnion(
    unionId: string,
    payload: Partial<{
      status: UnionStatus;
      start_date: string;
      end_date: string;
      notes: string;
    }>,
  ): Promise<{ union: UnionRecord }> {
    return request<{ union: UnionRecord }>(`/api/unions/${encodeURIComponent(unionId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  deleteUnion(unionId: string): Promise<void> {
    return request<void>(`/api/unions/${encodeURIComponent(unionId)}`, {
      method: 'DELETE',
    });
  },

  upsertRelation(payload: {
    child_id: string;
    parent_id: string;
    union_id?: string | null;
    relation_type?: RelationType;
  }): Promise<{ relation: ParentChild }> {
    return request<{ relation: ParentChild }>('/api/relations', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  createUnknownParentSlot(
    payload: { child_id: string; union_id?: string | null; relation_type?: RelationType },
    workspaceRevision: string,
  ): Promise<{ unknown_parent_slot: UnknownParentSlot }> {
    return request<{ unknown_parent_slot: UnknownParentSlot }>('/api/unknown-parent-slots', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...payload, expected_workspace_revision: workspaceRevision }),
    });
  },

  deleteUnknownParentSlot(
    slotId: string,
    workspaceRevision: string,
  ): Promise<{ deleted: { id: string } }> {
    return request<{ deleted: { id: string } }>(
      '/api/unknown-parent-slots/' + encodeURIComponent(slotId),
      {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ expected_workspace_revision: workspaceRevision }),
      },
    );
  },

  resolveUnknownParentSlot(
    slotId: string,
    payload: { parent_id: string; union_id?: string | null },
    workspaceRevision: string,
  ): Promise<{ resolved_slot_id: string; relation: ParentChild }> {
    return request<{ resolved_slot_id: string; relation: ParentChild }>(
      '/api/unknown-parent-slots/' + encodeURIComponent(slotId) + '/resolve',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, expected_workspace_revision: workspaceRevision }),
      },
    );
  },

  deleteRelation(childId: string, parentId: string): Promise<void> {
    return request<void>(
      `/api/relations/${encodeURIComponent(childId)}/${encodeURIComponent(parentId)}`,
      { method: 'DELETE' },
    );
  },

  listSources(search = ''): Promise<{ sources: SourceRecord[] }> {
    const qs = search.trim() ? `?search=${encodeURIComponent(search.trim())}` : '';
    return request<{ sources: SourceRecord[] }>(`/api/sources${qs}`);
  },

  addPersonSource(
    personId: string,
    payload: {
      source_id?: string;
      source_type?: SourceType;
      title?: string;
      reference?: string;
      notes?: string;
      citation_note?: string;
    },
  ): Promise<{ source: SourceRecord; sources: PersonSourceItem[] }> {
    return request<{ source: SourceRecord; sources: PersonSourceItem[] }>(
      `/api/persons/${encodeURIComponent(personId)}/sources`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    );
  },

  removePersonSource(
    personId: string,
    sourceId: string,
  ): Promise<{ removed: { person_id: string; source_id: string }; sources: PersonSourceItem[] }> {
    return request<{ removed: { person_id: string; source_id: string }; sources: PersonSourceItem[] }>(
      `/api/persons/${encodeURIComponent(personId)}/sources/${encodeURIComponent(sourceId)}`,
      { method: 'DELETE' },
    );
  },

  listTrash(): Promise<{ items: TrashItem[]; revision: number }> {
    return request<{ items: TrashItem[]; revision: number }>('/api/trash');
  },

  permanentlyDeleteTrashItem(trashItemId: string, expectedRevision: number): Promise<{ purged: string[]; revision: number }> {
    return request<{ purged: string[]; revision: number }>(
      `/api/trash/${encodeURIComponent(trashItemId)}/purge`,
      { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_revision: expectedRevision }) },
    );
  },

  permanentlyDeleteAllTrash(expectedRevision: number): Promise<{ purged: string[]; revision: number }> {
    return request<{ purged: string[]; revision: number }>('/api/trash/purge', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ expected_revision: expectedRevision }),
    });
  },

  listQuarantinedTrash(): Promise<{ items: QuarantinedTrashItem[] }> {
    return request<{ items: QuarantinedTrashItem[] }>('/api/trash/quarantine');
  },

  restoreTrashItem(trashItemId: string): Promise<{ restored_person_id: string; message: string }> {
    return request<{ restored_person_id: string; message: string }>(
      `/api/trash/${encodeURIComponent(trashItemId)}/restore`,
      { method: 'POST' },
    );
  },

  undo(): Promise<{ undone_label: string; message?: string; tree: TreeSnapshot }> {
    return request<{ undone_label: string; message?: string; tree: TreeSnapshot }>('/api/undo', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({}),
    });
  },

  seedSample(): Promise<TreeSnapshot> {
    return request<TreeSnapshot>('/api/package/seed-sample', { method: 'POST' });
  },

  createNewTree(treeName: string): Promise<TreeSnapshot> {
    return request<TreeSnapshot>('/api/package/new', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tree_name: treeName }),
    });
  },

  importPackage(file: File): Promise<{ meta: TreeMeta; tree: TreeSnapshot; warning?: string | null }> {
    const form = new FormData();
    form.append('file', file);
    return request<{ meta: TreeMeta; tree: TreeSnapshot; warning?: string | null }>(
      '/api/package/import',
      {
        method: 'POST',
        body: form,
      },
    );
  },

  async exportPackageBlob(): Promise<Blob> {
    await assertApiCompatibility(true);
    let res: Response;
    try {
      res = await fetch('/api/package/export');
    } catch (err) {
      throw new ApiError(
        translateBackendError(err),
        0,
        'NETWORK_ERROR',
        'Ellenőrizd a kapcsolatot, majd próbáld meg újra a mentést.',
      );
    }
    if (!res.ok) {
      throw await parseErrorResponse(res);
    }
    const blob = await res.blob();
    if (!blob || blob.size === 0) {
      throw new ApiError(
        'A letöltött .ftree mentési fájl üres.',
        res.status,
        'EMPTY_EXPORT',
      );
    }
    return blob;
  },

  importGedcom(file: File): Promise<GedcomImportResponse> {
    const form = new FormData();
    form.append('file', file);
    return request<GedcomImportResponse>('/api/gedcom/import', {
      method: 'POST',
      body: form,
    });
  },

  async exportGedcomBlob(): Promise<Blob> {
    await assertApiCompatibility(true);
    let res: Response;
    try {
      res = await fetch('/api/gedcom/export');
    } catch (err) {
      throw new ApiError(
        translateBackendError(err),
        0,
        'NETWORK_ERROR',
        'Ellenőrizd a kapcsolatot, majd próbáld meg újra a GEDCOM exportálást.',
      );
    }
    if (!res.ok) {
      throw await parseErrorResponse(res);
    }
    const blob = await res.blob();
    if (!blob || blob.size === 0) {
      throw new ApiError(
        'Az exportált GEDCOM (.ged) fájl üres.',
        res.status,
        'EMPTY_GEDCOM',
      );
    }
    return blob;
  },
};
