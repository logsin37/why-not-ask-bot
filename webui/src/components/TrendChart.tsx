import { Badge, Empty, Flex, Space, Table, Tooltip, theme } from 'antd';
import type { TableProps } from 'antd';
import type { CSSProperties } from 'react';
import { shortDate, toCount } from '../format';
import type { TrendPoint } from '../types';

const PLOT: CSSProperties = { display: 'flex', gap: 8, height: 160, paddingTop: 4 };
const COLUMN: CSSProperties = {
  flex: '1 1 0',
  minWidth: 0,
  height: '100%',
  display: 'flex',
  flexDirection: 'column',
  justifyContent: 'flex-end',
  gap: 1,
};
const SEGMENT: CSSProperties = { flex: 'none', minHeight: 2, borderRadius: '2px 2px 0 0' };
const SEGMENT_EMPTY: CSSProperties = { ...SEGMENT, height: 2, background: 'rgba(0, 0, 0, 0.08)', borderRadius: 0 };
const AXIS: CSSProperties = { display: 'flex', gap: 8, marginTop: 6, paddingTop: 6, borderTop: '1px solid #f0f0f0' };
const AXIS_LABEL: CSSProperties = {
  ...COLUMN,
  height: undefined,
  textAlign: 'center',
  fontSize: 12,
  color: 'rgba(0, 0, 0, 0.45)',
  fontVariantNumeric: 'tabular-nums',
};

function dayTotal(day: TrendPoint): number {
  return toCount(day.allow) + toCount(day.block) + toCount(day.error);
}

/**
 * Stacked column chart of the last seven days, built from plain CSS (no chart library).
 * The plot is exposed to assistive technology as one labelled image; the companion table
 * carries the exact numbers.
 */
export function TrendChart({ trend }: { trend: TrendPoint[] }) {
  const { token } = theme.useToken();
  const max = trend.reduce((peak, day) => Math.max(peak, dayTotal(day)), 0);
  const summary = trend.map((day) => `${shortDate(day.date)}：放行 ${day.allow}、拦截 ${day.block}、错误 ${day.error}`).join('；');
  const totals = trend.reduce(
    (acc, day) => ({ allow: acc.allow + toCount(day.allow), block: acc.block + toCount(day.block), error: acc.error + toCount(day.error) }),
    { allow: 0, block: 0, error: 0 },
  );

  const columns: TableProps<TrendPoint>['columns'] = [
    { title: '日期', dataIndex: 'date', render: (value: string) => value },
    { title: '放行', dataIndex: 'allow', align: 'end', render: (value: number) => toCount(value) },
    { title: '拦截', dataIndex: 'block', align: 'end', render: (value: number) => toCount(value) },
    { title: '错误', dataIndex: 'error', align: 'end', render: (value: number) => toCount(value) },
    { title: '合计', key: 'total', align: 'end', render: (_: unknown, day: TrendPoint) => dayTotal(day) },
  ];

  if (trend.length === 0) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="暂无趋势数据" />;

  return (
    <Flex vertical gap="middle">
      <Space wrap size={[16, 8]}>
        <Badge color={token.colorSuccess} text="放行" />
        <Badge color={token.colorWarning} text="拦截" />
        <Badge color={token.colorError} text="错误" />
      </Space>
      <div style={PLOT} role="img" aria-label={`近 ${trend.length} 天审核趋势：${summary}`}>
        {trend.map((day) => (
          <Tooltip
            key={day.date}
            title={
              <div>
                <div>{day.date}</div>
                <div>
                  放行 {day.allow} · 拦截 {day.block} · 错误 {day.error}
                </div>
              </div>
            }
          >
            <div style={COLUMN}>
              {max > 0 ? (
                <>
                  {toCount(day.allow) > 0 && (
                    <div style={{ ...SEGMENT, height: `${(day.allow / max) * 100}%`, background: token.colorSuccess }} />
                  )}
                  {toCount(day.block) > 0 && (
                    <div style={{ ...SEGMENT, height: `${(day.block / max) * 100}%`, background: token.colorWarning }} />
                  )}
                  {toCount(day.error) > 0 && (
                    <div style={{ ...SEGMENT, height: `${(day.error / max) * 100}%`, background: token.colorError }} />
                  )}
                </>
              ) : null}
              {dayTotal(day) === 0 && <div style={SEGMENT_EMPTY} />}
            </div>
          </Tooltip>
        ))}
      </div>
      <div style={AXIS} aria-hidden="true">
        {trend.map((day) => (
          <div key={day.date} style={AXIS_LABEL}>
            {shortDate(day.date)}
          </div>
        ))}
      </div>
      <Table<TrendPoint>
        size="small"
        rowKey="date"
        pagination={false}
        columns={columns}
        dataSource={trend}
        scroll={{ x: 'max-content' }}
        summary={() => (
          <Table.Summary fixed>
            <Table.Summary.Row>
              <Table.Summary.Cell index={0}>合计</Table.Summary.Cell>
              <Table.Summary.Cell index={1} align="end">
                {totals.allow}
              </Table.Summary.Cell>
              <Table.Summary.Cell index={2} align="end">
                {totals.block}
              </Table.Summary.Cell>
              <Table.Summary.Cell index={3} align="end">
                {totals.error}
              </Table.Summary.Cell>
              <Table.Summary.Cell index={4} align="end">
                {totals.allow + totals.block + totals.error}
              </Table.Summary.Cell>
            </Table.Summary.Row>
          </Table.Summary>
        )}
      />
    </Flex>
  );
}
