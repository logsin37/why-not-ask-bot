import { useMemo } from 'react';
import { api } from './api';
import { useRequest } from './hooks';
import { channelLabel } from './labels';

export interface Option {
  value: string;
  label: string;
}

export interface BotOption extends Option {
  channel: string;
}

/**
 * Channel / Bot / model options for the review and session filters.
 * Served by GET /api/record-filters from stored records, so retired accounts and historical
 * models stay selectable. One request per page.
 */
export function useRecordFilters() {
  const state = useRequest((signal) => api.recordFilters({ signal }), []);

  const { channelOptions, botOptions, modelOptions } = useMemo(() => {
    const data = state.data;
    const accounts = Array.isArray(data?.accounts) ? data.accounts : [];
    const models = Array.isArray(data?.models) ? data.models : [];
    const channels = Array.from(
      new Set(accounts.map((account) => account?.channel).filter((channel): channel is string => typeof channel === 'string' && channel !== '')),
    );
    return {
      channelOptions: channels.map((value) => ({ value, label: channelLabel(value) })),
      botOptions: accounts
        .filter((account) => typeof account?.id === 'string' && account.id !== '')
        .map((account) => ({
          value: account.id,
          label: account.channel ? `${account.id}（${channelLabel(account.channel)}）` : account.id,
          channel: account.channel ?? '',
        })),
      modelOptions: models.filter((model): model is string => typeof model === 'string' && model !== '').map((model) => ({ value: model, label: model })),
    };
  }, [state.data]);

  return { loading: state.loading, error: state.error, channelOptions, botOptions, modelOptions };
}
