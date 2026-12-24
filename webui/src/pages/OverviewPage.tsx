import { CheckCircleFilled, StopFilled } from '@ant-design/icons';
import { Alert, Card, Col, Empty, Flex, Row, Skeleton, Statistic, Table, Typography, theme } from 'antd';
import type { Columns } from '../types';
import { useEffect, useState } from 'react';
import { LoadError, PageHeader, UpdatedAt } from '../components/layout';
import { OutcomeTag, ReviewerCell } from '../components/Tags';
import { TrendChart } from '../components/TrendChart';
import { api } from '../api';
import { formatDateTime, formatDuration, toCount } from '../format';
import { useRequest } from '../hooks';
import { channelLabel, reasonLabel } from '../labels';
import type { DashboardData, ReviewRow } from '../types';

const { Text } = Typography;
const POLL_MS = 10000;

function BridgeCard({ data }: { data: DashboardData }) {
  const { token } = theme.useToken();
  const running = data.running === true;
  const state = running ? (data.busy ? '处理中' : '运行中') : '已停止';
  return (
    <Card>
      <Statistic
        title="桥接状态"
        value={state}
        prefix={
          running ? (
            <CheckCircleFilled style={{ color: token.colorSuccess }} />
          ) : (
            <StopFilled style={{ color: token.colorTextDisabled }} />
          )
        }
        valueStyle={{ color: running ? token.colorSuccess : undefined }}
      />
      <Text type="secondary" style={{ display: 'block', marginTop: 8 }}>
        {running ? (data.busy ? '有操作正在进行' : '后台在线，等待委托') : '后台未运行，不会接收或审核委托'}
      </Text>
      {data.error ? <Alert type="error" showIcon message={data.error} style={{ marginTop: 12 }} /> : null}
    </Card>
  );
}

function BotsCard({ data }: { data: DashboardData }) {
  const { token } = theme.useToken();
  const enabled = toCount(data.bots?.enabled);
  const online = toCount(data.bots?.online);
  const total = toCount(data.bots?.total);
  return (
    <Card>
      <Flex align="flex-start" justify="space-between" gap="large" wrap>
        <Statistic title="已启用的机器人" value={enabled} suffix={`/ 共 ${total} 个`} />
        <Statistic
          title="在线（长连接已认证）"
          value={online}
          suffix={`/ 已启用 ${enabled} 个`}
          valueStyle={{ color: online > 0 ? token.colorSuccess : undefined }}
        />
      </Flex>
      <Text type="secondary" style={{ display: 'block', marginTop: 8 }}>
        {!data.running
          ? '桥接已停止，所有机器人离线'
          : online < enabled
            ? '有已启用的机器人离线，详情见机器人管理'
            : '已启用的机器人全部在线'}
      </Text>
    </Card>
  );
}

function TodayCard({ title, value, color }: { title: string; value: number; color: string }) {
  return (
    <Card size="small">
      <Statistic title={title} value={toCount(value)} valueStyle={{ color }} />
    </Card>
  );
}

const ERROR_COLUMNS: Columns<ReviewRow> = [
  { title: '开始时间', dataIndex: 'started', render: (value: number) => formatDateTime(value) },
  { title: '渠道', dataIndex: 'channel', render: (value: string | null) => channelLabel(value) },
  { title: 'Bot', dataIndex: 'account_id', render: (value: string | null) => value || '—' },
  // Who reviewed, as stored with the record; the model is only in the request detail.
  {
    title: '审核器',
    dataIndex: 'reviewer_code',
    ellipsis: true,
    render: (_: unknown, row: ReviewRow) => <ReviewerCell code={row.reviewer_code} name={row.reviewer_name} />,
  },
  { title: '结果', dataIndex: 'outcome', render: (value: string) => <OutcomeTag outcome={value} /> },
  { title: '原因', dataIndex: 'reason_code', render: (value: string | null) => reasonLabel(value) },
  { title: '耗时', dataIndex: 'elapsed_ms', align: 'end', render: (value: number | null) => formatDuration(value) },
];

function RecentErrors({ rows }: { rows: ReviewRow[] }) {
  return (
    <Card title="最近审核错误" extra={<Text type="secondary">详情见 Bot › 审核记录</Text>}>
      <Table<ReviewRow>
        size="small"
        rowKey={(row, index) => `${row.id}-${index ?? 0}`}
        pagination={false}
        columns={ERROR_COLUMNS}
        dataSource={rows}
        scroll={{ x: 'max-content' }}
        locale={{ emptyText: <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="最近没有审核错误" /> }}
      />
    </Card>
  );
}

function Dashboard({ data }: { data: DashboardData }) {
  const { token } = theme.useToken();
  const trend = Array.isArray(data.trend) ? data.trend : [];
  const errors = Array.isArray(data.recent_errors) ? data.recent_errors : [];
  return (
    <Flex vertical gap="middle">
      <Row gutter={[16, 16]}>
        <Col xs={24} md={12} lg={8}>
          <BridgeCard data={data} />
        </Col>
        <Col xs={24} md={12} lg={16}>
          <BotsCard data={data} />
        </Col>
      </Row>
      <Row gutter={[16, 16]}>
        <Col xs={24} sm={8}>
          <TodayCard title="今日放行" value={toCount(data.today?.allow)} color={token.colorSuccess} />
        </Col>
        <Col xs={24} sm={8}>
          <TodayCard title="今日拦截" value={toCount(data.today?.block)} color={token.colorWarning} />
        </Col>
        <Col xs={24} sm={8}>
          <TodayCard title="今日错误" value={toCount(data.today?.error)} color={token.colorError} />
        </Col>
      </Row>
      <Card title="近 7 天审核趋势">
        <TrendChart trend={trend} />
      </Card>
      <RecentErrors rows={errors} />
    </Flex>
  );
}

/** Pure display: cards only, refreshed by polling while the tab is visible; no actions. */
export function OverviewPage() {
  const state = useRequest((signal) => api.dashboard({ signal }), [], { keepPreviousData: true });
  const { reload } = state;
  const [updatedAt, setUpdatedAt] = useState<number | null>(null);

  useEffect(() => {
    const tick = () => {
      if (document.visibilityState === 'visible') reload();
    };
    const timer = window.setInterval(tick, POLL_MS);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [reload]);

  useEffect(() => {
    if (state.data) setUpdatedAt(Date.now());
  }, [state.data]);

  return (
    <>
      <PageHeader title="总览" description="桥接、机器人与今日审核概况（只读，每 10 秒自动刷新）" extra={<UpdatedAt at={updatedAt} />} />
      {state.error && <LoadError error={state.error} />}
      {state.data && <Dashboard data={state.data} />}
      {!state.data && state.loading && <Skeleton active paragraph={{ rows: 10 }} />}
      {!state.data && !state.loading && !state.error && <Empty description="暂无数据" />}
    </>
  );
}
