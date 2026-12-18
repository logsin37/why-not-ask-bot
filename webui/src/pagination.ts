import type { TablePaginationConfig } from 'antd';
import { DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS, parsePage, parsePageSize } from './hooks';
import { useSearchParams } from './router';

/** Server-side pagination state kept in the URL (`page`, `page_size`). */
export function usePaging() {
  const [params, setParams] = useSearchParams();
  const page = parsePage(params.get('page'));
  const pageSize = parsePageSize(params.get('page_size'));
  const onPageChange = (pagination: TablePaginationConfig) => {
    const nextSize = pagination.pageSize ?? DEFAULT_PAGE_SIZE;
    setParams({
      page: (pagination.current ?? 1) > 1 ? pagination.current : undefined,
      page_size: nextSize !== DEFAULT_PAGE_SIZE ? nextSize : undefined,
    });
  };
  return { params, setParams, page, pageSize, onPageChange };
}

export function tablePagination(total: number, page: number, pageSize: number): TablePaginationConfig {
  return {
    current: page,
    pageSize,
    total,
    showSizeChanger: true,
    pageSizeOptions: PAGE_SIZE_OPTIONS,
    showTotal: (count) => `共 ${count} 条`,
  };
}
