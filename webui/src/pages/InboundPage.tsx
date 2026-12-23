import { Alert, Button, Descriptions, Empty, Flex, Select, Steps, Table, Tag, Tooltip, Typography } from 'antd';
import { api } from '../api';
import { DetailDrawer } from '../components/DetailDrawer';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { useReviewDrawer } from '../components/ReviewDrawer';
import { ChatTypeTag } from '../components/Tags';
import { formatDateTime } from '../format';
import { readFilter, useDrawerSelection, useRequest } from '../hooks';
import { CHAT_TYPE_LABELS, channelLabel, reasonLabel } from '../labels';
import { tablePagination, usePaging } from '../pagination';
import type { Columns, InboundRow, InboundStatus, InboundStep, InboundStepStatus, InboundType } from '../types';
import { useRecordFilters } from '../useFilterOptions';

const TYPES: Record<InboundType, string> = { conversation: '会话', binding: '用户绑定', task_command: '任务命令', unknown: '未知' };
const STATUSES: Record<InboundStatus, { label: string; color: string }> = {
  completed: { label: '完成', color: 'green' },
  running: { label: '处理中', color: 'purple' },
  cancelling: { label: '正在取消', color: 'processing' },
  cancelled: { label: '已取消', color: 'blue' },
  rejected: { label: '拒绝', color: 'gold' },
  error: { label: '错误', color: 'red' },
};
const STEP_STATUS: Record<InboundStepStatus, { label: string; color: string }> = {
  wait: { label: '未执行', color: '#a3a3a3' },
  success: { label: '执行成功', color: '#389e0d' },
  running: { label: '正在执行', color: '#722ed1' },
  cancelling: { label: '正在取消', color: '#08979c' },
  cancelled: { label: '已取消', color: '#1677ff' },
  rejected: { label: '拒绝', color: '#d48806' },
  error: { label: '错误', color: '#d92d20' },
};
const STEP_TITLE: Record<string, string> = {
  identity: '绑定检测', command_parse: '命令解析', command_execute: '命令执行', image: '图片处理', review: '安全预检',
  dispatch: '任务下发', harness: 'Harness 执行', reply: '回送企微', cancel: '取消', continue_validation: '续接校验',
  format: '格式检测', cli: 'wecom-cli 调用', verify: '结果核验', bind: '用户绑定', unknown: '未知',
};
const FLOW: Record<InboundType, string[]> = {
  conversation: ['identity', 'image', 'review', 'dispatch', 'harness', 'reply'],
  binding: ['format', 'cli', 'verify', 'bind', 'reply'],
  task_command: ['identity', 'command_parse', 'command_execute', 'reply'],
  unknown: ['unknown'],
};

type StepSelection = { row: InboundRow; step: InboundStep };

function InboxSteps({ row, onDetail }: { row: InboundRow; onDetail: (detail: StepSelection) => void }) {
  const keys = [...FLOW[row.type]];
  // /继续 仍是会话；续接校验失败时后端才给出 continue_validation，节点紧跟绑定检测。
  if (row.type === 'conversation' && row.steps.some((step) => step.key === 'continue_validation')) {
    keys.splice(keys.indexOf('identity') + 1, 0, 'continue_validation');
  }
  // 任务命令固定四步；通用的取消节点只补充到其他类型。
  if (row.type !== 'task_command' && row.steps.some((step) => step.key === 'cancel')) keys.push('cancel');
  const steps = keys.map((key) => row.steps.find((step) => step.key === key) ?? { key, status: 'wait', detail: null } as const);
  return (
    <Steps
      type="dot"
      size="small"
      responsive={false}
      className="inbound-steps"
      items={steps.map((step) => ({ key: step.key, title: STEP_TITLE[step.key], status: 'wait' }))}
      iconRender={(_, { index }) => {
        const step = steps[index];
        const { label, color } = STEP_STATUS[step.status];
        const name = `${STEP_TITLE[step.key]}：${label}`;
        const dot = <span className="inbound-dot" style={{ backgroundColor: color }} />;
        return (
          <Tooltip title={step.detail && step.status === 'success' ? `${name}（${step.detail}）` : name}>
            {step.status === 'error' || step.status === 'rejected' || step.status === 'cancelled' || step.status === 'cancelling' ? (
              <button type="button" className="inbound-step-button" aria-label={`${name}，查看详情`}
                onClick={() => onDetail({ row, step })}>{dot}</button>
            ) : <span className="inbound-step-icon" role="img" aria-label={name}>{dot}</span>}
          </Tooltip>
        );
      }}
    />
  );
}

function StepDetail({ selected, open, close }: { selected?: StepSelection; open: boolean; close: () => void }) {
  const review = useReviewDrawer();
  const { row, step } = selected ?? {};
  return (
    <DetailDrawer open={open} onClose={close} title={step ? STEP_TITLE[step.key] : '节点详情'}>
      {row && step && (
        <Flex vertical gap={16}>
          <Alert type={step.status === 'error' ? 'error' : step.status === 'rejected' ? 'warning' : 'info'} showIcon
            message={step.detail || STEP_STATUS[step.status].label} />
          <Descriptions size="small" column={1} items={[
            { key: 'seq', label: '入站序号', children: row.seq },
            { key: 'message', label: '消息 ID', children: <Typography.Text copyable>{row.message_id}</Typography.Text> },
            { key: 'source', label: '渠道消息类型', children: row.message_type || '—' },
            ...(row.task_id ? [{ key: 'task', label: '任务编号', children: row.task_id }] : []),
            ...(step.reason_code ? [{ key: 'reason', label: '审核原因', children: reasonLabel(step.reason_code) }] : []),
            ...(step.http_status ? [{ key: 'http', label: 'HTTP 状态', children: step.http_status }] : []),
            ...(step.finish_reason ? [{ key: 'finish', label: '结束原因', children: step.finish_reason }] : []),
          ]} />
          {step.review_id && <Button onClick={() => review(step.review_id!)}>查看审核详情 #{step.review_id}</Button>}
        </Flex>
      )}
    </DetailDrawer>
  );
}

function columns(onDetail: (detail: StepSelection) => void): Columns<InboundRow> {
  return [
    { title: '收到时间', dataIndex: 'received', render: formatDateTime },
    { title: '渠道', dataIndex: 'channel', render: channelLabel },
    { title: 'Bot', dataIndex: 'account_id' },
    { title: '会话类型', dataIndex: 'chat_type', render: (value: string) => <ChatTypeTag chatType={value} /> },
    { title: '会话 ID', dataIndex: 'chat_id', width: 112, ellipsis: true },
    { title: '状态', dataIndex: 'status', render: (value: InboundStatus) => <Tag color={STATUSES[value].color}>{STATUSES[value].label}</Tag> },
    { title: '类型', dataIndex: 'type', render: (value: InboundType) => TYPES[value] },
    { title: '处理流程', key: 'steps', render: (_, row) => <InboxSteps row={row} onDetail={onDetail} /> },
  ];
}

const asOptions = (labels: Record<string, string>) => Object.entries(labels).map(([value, label]) => ({ value, label }));

export function InboundPage() {
  const { params, setParams, page, pageSize, onPageChange } = usePaging();
  const channel = readFilter(params, 'channel');
  const accountId = readFilter(params, 'account_id');
  const chatType = readFilter(params, 'chat_type');
  const type = readFilter(params, 'type');
  const status = readFilter(params, 'status');
  const filters = useRecordFilters();
  const state = useRequest(
    (signal) => api.inbound({ page, page_size: pageSize, channel, account_id: accountId, chat_type: chatType, type, status }, { signal }),
    [page, pageSize, channel, accountId, chatType, type, status],
  );
  const drawer = useDrawerSelection<StepSelection>();
  const botOptions = channel ? filters.botOptions.filter((option) => option.channel === channel) : filters.botOptions;
  return (
    <>
      <PageHeader title="消息入站记录" description="跟踪每条消息的处理和回执。点击取消、拒绝或错误节点查看详情。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />} />
      <Flex wrap gap="small" align="center" style={{ marginBottom: 12 }}>
        <Select aria-label="渠道" prefix="渠道" allowClear placeholder="全部" style={{ width: 150 }}
          options={filters.channelOptions} loading={filters.loading} value={channel}
          onChange={(value) => setParams({ channel: value, account_id: undefined, page: undefined })} />
        <Select aria-label="Bot" prefix="Bot" allowClear placeholder="全部" style={{ width: 220 }}
          options={botOptions} loading={filters.loading} value={accountId}
          onChange={(value) => setParams({ account_id: value, page: undefined })} />
        <Select aria-label="会话类型" prefix="会话" allowClear placeholder="全部" style={{ width: 132 }}
          options={asOptions(CHAT_TYPE_LABELS)} value={chatType}
          onChange={(value) => setParams({ chat_type: value, page: undefined })} />
        <Select aria-label="类型" prefix="类型" allowClear placeholder="全部" style={{ width: 144 }}
          options={asOptions(TYPES)} value={type} onChange={(value) => setParams({ type: value, page: undefined })} />
        <Select aria-label="状态" prefix="状态" allowClear placeholder="全部" style={{ width: 136 }}
          options={Object.entries(STATUSES).map(([value, { label }]) => ({ value, label }))} value={status}
          onChange={(value) => setParams({ status: value, page: undefined })} />
      </Flex>
      <Flex wrap gap={12} className="inbound-legend">
        {Object.entries(STEP_STATUS).map(([key, { label, color }]) => (
          <span key={key}><span className="inbound-dot" style={{ backgroundColor: color }} /> {label}</span>
        ))}
      </Flex>
      {filters.error && <Alert type="warning" showIcon message="筛选项加载失败" description={filters.error.message} />}
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      <Table<InboundRow> rowKey="seq" size="small" columns={columns(drawer.open)} dataSource={state.data?.items ?? []}
        loading={state.loading} pagination={tablePagination(state.data?.total ?? 0, page, pageSize)}
        onChange={(pagination) => onPageChange(pagination)} scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={state.error ? '数据未加载，请先重试' : '没有符合条件的入站消息'} /> }} />
      <StepDetail selected={drawer.current} open={drawer.isOpen} close={drawer.close} />
    </>
  );
}
