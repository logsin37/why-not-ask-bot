import { useMemo } from 'react';
import { api } from './api';
import { useRequest } from './hooks';
import { channelLabel, titledCode } from './labels';

export interface Option {
  value: string;
  label: string;
}

export interface BotOption extends Option {
  channel: string;
}

/**
 * Channel / Bot / reviewer options for the review and session filters.
 * Served by GET /api/record-filters from stored records, so retired accounts and the reviewers
 * records were made with stay selectable. One request per page.
 */
export function useRecordFilters() {
  const state = useRequest((signal) => api.recordFilters({ signal }), []);

  const { channelOptions, botOptions, reviewerOptions } = useMemo(() => {
    const data = state.data;
    const accounts = Array.isArray(data?.accounts) ? data.accounts : [];
    const reviewers = Array.isArray(data?.reviewers) ? data.reviewers : [];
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
      // The name is the one stored with the records, so a renamed reviewer still reads as it did then.
      reviewerOptions: reviewers
        .filter((reviewer) => typeof reviewer?.code === 'string' && reviewer.code !== '')
        .map((reviewer) => ({ value: reviewer.code, label: titledCode(reviewer.code, typeof reviewer.name === 'string' ? reviewer.name : null) })),
    };
  }, [state.data]);

  return { loading: state.loading, error: state.error, channelOptions, botOptions, reviewerOptions };
}
