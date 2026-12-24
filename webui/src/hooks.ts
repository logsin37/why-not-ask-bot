import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { isAbortError } from './api';

export interface RequestState<T> {
  data: T | undefined;
  error: Error | undefined;
  loading: boolean;
  reload: () => void;
}

interface InternalState<T> {
  data?: T;
  error?: Error;
  loading: boolean;
}

function toError(error: unknown): Error {
  return error instanceof Error ? error : new Error(String(error));
}

/**
 * Runs `load` whenever `deps` change. Every run gets its own AbortController: the previous
 * request is aborted and its result ignored, so a slow old response can never overwrite a newer one.
 *
 * - `reload()` re-runs with the same deps and keeps the last data visible while loading.
 * - `keepPreviousData` also keeps it across dep changes and failures (paging inside one record).
 *   Otherwise a dep change or an error clears the data.
 */
export function useRequest<T>(
  load: (signal: AbortSignal) => Promise<T>,
  deps: ReadonlyArray<unknown>,
  { keepPreviousData = false }: { keepPreviousData?: boolean } = {},
): RequestState<T> {
  const loader = useRef(load);
  useEffect(() => {
    loader.current = load;
  });

  const [state, setState] = useState<InternalState<T>>({ loading: true });
  const [attempt, setAttempt] = useState(0);
  const lastAttempt = useRef(attempt);

  useEffect(() => {
    const manual = lastAttempt.current !== attempt;
    lastAttempt.current = attempt;
    setState((prev) => ({ loading: true, error: undefined, data: manual || keepPreviousData ? prev.data : undefined }));

    const controller = new AbortController();
    let active = true;
    loader.current(controller.signal).then(
      (data) => {
        if (active) setState({ loading: false, data, error: undefined });
      },
      (error: unknown) => {
        if (!active || isAbortError(error)) return;
        setState((prev) => ({ loading: false, error: toError(error), data: keepPreviousData ? prev.data : undefined }));
      },
    );
    return () => {
      active = false;
      controller.abort();
    };
    // deps deliberately drives the request; keepPreviousData is a per-call-site constant.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [...deps, attempt]);

  const reload = useCallback(() => setAttempt((value) => value + 1), []);
  return useMemo(() => ({ data: state.data, error: state.error, loading: state.loading, reload }), [state, reload]);
}

/** Outcome of one write: the task's own result, or the error that stopped it. */
export type MutationResult<T> = { ok: true; value: T } | { ok: false; error: Error };

export interface Mutation<TArgs extends unknown[], TResult> {
  running: boolean;
  /** Last failure; it stays visible until `reset()` or the next run. */
  error: Error | undefined;
  /** Runs the task and reports the outcome; a call while one is in flight fails with that reason. */
  run: (...args: TArgs) => Promise<MutationResult<TResult>>;
  reset: () => void;
}

const SKIPPED: MutationResult<never> = { ok: false, error: new Error('上一次操作还在进行，请稍候再试。') };

/**
 * One write request at a time. Unlike `useRequest` a write is never aborted or repeated: the
 * caller decides what a failure means, and the result is dropped only if the component is gone.
 */
export function useMutation<TArgs extends unknown[], TResult = void>(task: (...args: TArgs) => Promise<TResult>): Mutation<TArgs, TResult> {
  const latest = useRef(task);
  useEffect(() => {
    latest.current = task;
  });

  const [state, setState] = useState<{ running: boolean; error?: Error }>({ running: false });
  const inFlight = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const run = useCallback(async (...args: TArgs): Promise<MutationResult<TResult>> => {
    if (inFlight.current) return SKIPPED;
    inFlight.current = true;
    setState({ running: true });
    try {
      const value = await latest.current(...args);
      if (mounted.current) setState({ running: false });
      return { ok: true, value };
    } catch (error) {
      const failure: MutationResult<TResult> = { ok: false, error: toError(error) };
      if (mounted.current) setState({ running: false, error: failure.error });
      return failure;
    } finally {
      inFlight.current = false;
    }
  }, []);

  const reset = useCallback(() => setState({ running: false }), []);
  return useMemo(() => ({ running: state.running, error: state.error, run, reset }), [state, run, reset]);
}

export interface DrawerSelection<T> {
  isOpen: boolean;
  /** Last opened item; it stays while the drawer animates closed. */
  current: T | undefined;
  open: (item: T) => void;
  close: () => void;
}

/** Selection state for a read-only detail drawer that is fed by the first table column. */
export function useDrawerSelection<T>(): DrawerSelection<T> {
  const [state, setState] = useState<{ item: T; isOpen: boolean } | null>(null);
  const open = useCallback((item: T) => setState({ item, isOpen: true }), []);
  const close = useCallback(() => setState((prev) => (prev?.isOpen ? { item: prev.item, isOpen: false } : prev)), []);
  return useMemo(
    () => ({ isOpen: state?.isOpen ?? false, current: state?.item, open, close }),
    [state, open, close],
  );
}

export const DEFAULT_PAGE_SIZE = 20;
export const PAGE_SIZE_OPTIONS = ['10', '20', '50'];

export function parsePage(value: string | null | undefined): number {
  const page = Number(value);
  return Number.isInteger(page) && page >= 1 && page <= 1_000_000 ? page : 1;
}

export function parsePageSize(value: string | null | undefined): number {
  const size = Number(value);
  return PAGE_SIZE_OPTIONS.includes(String(size)) ? size : DEFAULT_PAGE_SIZE;
}

/** Reads a filter value from the URL: blank, oversized or control-character values are ignored. */
export function readFilter(params: URLSearchParams, key: string): string | undefined {
  const value = params.get(key)?.trim();
  if (!value || value.length > 200 || /[\u0000-\u001f\u007f]/.test(value)) return undefined;
  return value;
}

export function pageCount(total: number, pageSize: number): number {
  return Math.max(1, Math.ceil(total / Math.max(1, pageSize)));
}
