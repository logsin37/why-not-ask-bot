import { EyeOutlined } from '@ant-design/icons';
import { Button, Empty, Table, Typography } from 'antd';
import { api } from '../api';
import { DetailDrawer } from '../components/DetailDrawer';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { ScheduledTaskBody } from '../components/ScheduledTaskDetail';
import { ScheduledTaskStatusTag } from '../components/Tags';
import { formatDateTime } from '../format';
import { useDrawerSelection, useRequest } from '../hooks';
import { scheduledTaskTypeLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { Columns, ScheduledTaskRow } from '../types';

const { Text } = Typography;

const COLUMNS = (open: (row: ScheduledTaskRow) => void): Columns<ScheduledTaskRow> => [
  {
    title: '任务 ID',
    dataIndex: 'task_id',
    render: (value: string) => (
      <Text className="mono" copyable={{ text: value }} style={{ wordBreak: 'break-all' }}>
        {value}
      </Text>
    ),
  },
  { title: '任务类型', dataIndex: 'task_type', render: (value: string) => scheduledTaskTypeLabel(value) },
  { title: '开始时间', dataIndex: 'started_at', render: (value: number) => formatDateTime(value) },
  { title: '结束时间', dataIndex: 'finished_at', render: (value: number | null) => formatDateTime(value) },
  { title: '状态', dataIndex: 'status', render: (value: string) => <ScheduledTaskStatusTag status={value} /> },
  {
    title: '操作',
    key: 'actions',
    fixed: 'right',
    width: 96,
    render: (_: unknown, row: ScheduledTaskRow) => (
      <Button type="link" size="small" icon={<EyeOutlined />} aria-haspopup="dialog" onClick={() => open(row)}>
        详情
      </Button>
    ),
  },
];

export function ScheduledTasksPage() {
  const { page, pageSize, onPageChange } = usePaging();
  const state = useRequest((signal) => api.scheduledTasks({ page, page_size: pageSize }, { signal }), [page, pageSize]);
  const drawer = useDrawerSelection<ScheduledTaskRow>();
  const current = drawer.current;
  return (
    <>
      <PageHeader
        title="定时任务记录"
        description="定时任务按各自计划执行（附件清理为每天当地 00:00，默认间隔 24 小时）：首次启动立即执行，重启仅在最近计划点漏跑（上次实际开始早于该点）且距上次开始已满该任务默认间隔时才补做一次，跳过不记新行。每执行一次记一行，最新的在最上面。点「详情」查看逐项结果。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<ScheduledTaskRow>
        rowKey="id"
        columns={COLUMNS(drawer.open)}
        dataSource={state.data?.items ?? []}
        loading={state.loading}
        pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)}
        scroll={{ x: 'max-content' }}
        locale={{
          emptyText: (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description={state.error ? '数据未加载，请先重试' : '还没有定时任务记录：首次启动会执行第一轮，重启跳过不记新行'}
            />
          ),
        }}
      />
      <DetailDrawer
        open={drawer.isOpen}
        onClose={drawer.close}
        title={current ? `定时任务详情 · ${scheduledTaskTypeLabel(current.task_type)}` : '定时任务详情'}
      >
        {current && <ScheduledTaskBody key={current.id} id={current.id} />}
      </DetailDrawer>
    </>
  );
}
