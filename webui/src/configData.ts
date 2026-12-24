import type { TablePaginationConfig } from 'antd';
import { useEffect, useMemo } from 'react';
import type { PageQuery, RequestOptions } from './api';
import { isPlainObject } from './format';
import { pageCount, useRequest, type RequestState } from './hooks';
import { usePaging } from './pagination';
import type { AccountConfig, ModelConfig, PromptConfig, ResourceConfig, RoleConfig } from './types';

/** Rows read for an option list in one request; the record endpoints accept at most 100 per page. */
const OPTION_PAGE_SIZE = 100;

/** Anything a list endpoint may answer: a bare array or an object with optional `items` / `total` (and possibly more). */
export type ListLike<T> = T[] | { items?: T[] | null; total?: number | null };

/** Rows of a list answer: a bare array or `{ items, total, … }`. Anything else reads as empty. */
export function itemsOf<T>(data: ListLike<T> | null | undefined): T[] {
  if (data == null) return [];
  if (Array.isArray(data)) return data;
  const items: unknown = data.items;
  return Array.isArray(items) ? (items as T[]) : [];
}

/** Row count of a list answer; a bare array is its own total. */
export function totalOf<T>(data: ListLike<T> | null | undefined): number {
  if (data == null) return 0;
  if (Array.isArray(data)) return data.length;
  const total: unknown = data.total;
  return typeof total === 'number' && Number.isFinite(total) && total >= 0 ? total : itemsOf(data).length;
}

/** `code` of every configuration item: lowercase first, then `[a-z0-9_-]`, at most 48 characters. */
export const CODE_PATTERN = /^[a-z][a-z0-9_-]{0,47}$/;
export const CODE_MESSAGE = '小写字母开头，只能用小写字母、数字、_ 和 -，最长 48 位';

// ---- 读取字段的别名：后端现在的名字在前，早期约定的名字作为兜底 ----

export function modelHasKey(model: ModelConfig): boolean {
  return model.hasApiKey ?? model.hasKey ?? false;
}

export function promptScene(prompt: PromptConfig): string {
  return prompt.scene ?? prompt.scenarioCode ?? '';
}

export function roleResourceCodes(role: RoleConfig): string[] {
  return role.resources ?? role.resourceCodes ?? [];
}

export function accountRoles(account: AccountConfig): string[] {
  return account.roles ?? account.roleCodes ?? [];
}

export function accountDefaultRole(account: AccountConfig): string | null {
  return account.defaultRole ?? account.defaultRoleCode ?? null;
}

/** The reviewer a session of this Bot uses when it has no override; null when the Bot sets none. */
export function accountDefaultReviewer(account: AccountConfig): string | null {
  return account.defaultReviewerCode ?? null;
}

/** A Skill discovered under `~/.agents/skills`: listed by the backend, read-only here. */
export function isDynamicResource(resource: ResourceConfig): boolean {
  return resource.dynamic === true || resource.source === 'skill';
}

/** Native action names the backend knows, carried by GET /api/resources next to the rows. */
export function nativeActionsOf(data: unknown): string[] {
  const value: unknown = isPlainObject(data) ? data.nativeActions : undefined;
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string' && item !== '') : [];
}

export interface ConfigList<T> extends RequestState<ListLike<T>> {
  items: T[];
  total: number;
  page: number;
  pageSize: number;
  onPageChange: (pagination: TablePaginationConfig) => void;
}

/** One configuration collection as a paged table; the page lives in the URL like the record pages. */
export function useConfigList<T>(load: (query: PageQuery, options?: RequestOptions) => Promise<ListLike<T>>): ConfigList<T> {
  const { page, pageSize, onPageChange, setParams } = usePaging();
  const state = useRequest((signal) => load({ page, page_size: pageSize }, { signal }), [page, pageSize], { keepPreviousData: true });
  const items = useMemo(() => itemsOf(state.data), [state.data]);
  const total = totalOf(state.data);
  useEffect(() => {
    // Rows may have been deleted meanwhile: fall back to the last page that still has rows.
    if (!state.error && items.length === 0 && total > 0 && page > 1) setParams({ page: pageCount(total, pageSize) });
  }, [state.error, items.length, total, page, pageSize, setParams]);
  return { ...state, items, total, page, pageSize, onPageChange };
}

export interface ConfigItems<T> extends RequestState<ListLike<T>> {
  items: T[];
  /** The backend pages the collection and this request did not reach the end, so options may be missing. */
  truncated: boolean;
}

/** One whole collection for option lists and cross-reference checks (a single page of up to 100 rows). */
export function useConfigItems<T>(load: (query: PageQuery, options?: RequestOptions) => Promise<ListLike<T>>): ConfigItems<T> {
  const state = useRequest((signal) => load({ page: 1, page_size: OPTION_PAGE_SIZE }, { signal }), []);
  const items = useMemo(() => itemsOf(state.data), [state.data]);
  const truncated = totalOf(state.data) > items.length;
  return { ...state, items, truncated };
}
