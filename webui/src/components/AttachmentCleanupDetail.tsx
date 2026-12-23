import { Descriptions, Empty, Flex, Space, Table, Tag, Typography } from 'antd';
import { formatNumber, isPlainObject, own } from '../format';
import { deferReasonLabel } from '../labels';
import type { AttachmentCleanupDetail as CleanupCounts, Columns, DeferredAttachment, ScheduledTaskDetail } from '../types';
import { DESCRIPTION_STYLES } from './ConfigView';
import { JsonValue } from './JsonView';

const { Text } = Typography;

const REASON_COLORS: Record<string, string> = { unchecked: 'warning', delete_failed: 'error' };

/** 统计项的顺序即详情里的展示顺序；hint 说明口径。 */
const COUNTS: Array<{ key: keyof CleanupCounts; label: string; hint: string }> = [
  { key: 'scanned', label: '扫描到期数', hint: '登记已满保留时长、且不在传输中的附件' },
  { key: 'cleaned', label: '成功清理数', hint: '已移除的登记：原产物可能本来就不在，或已被替换而保留那个文件' },
  { key: 'replaced', label: '原文件被替换数', hint: '成功清理的部分里，原路径上已是别的文件，它保留不动' },
  { key: 'unchecked', label: '原产物无法核对数', hint: '登记保留，下次清理再试' },
  { key: 'delete_failed', label: '删除失败数', hint: '原产物或受控副本删除失败，登记保留，下次清理再试' },
];

const DEFERRED_COLUMNS: Columns<DeferredAttachment> = [
  {
    title: '附件 ID',
    dataIndex: 'id',
    render: (value: unknown) => (typeof value === 'string' ? <span className="mono">{value}</span> : '—'),
  },
  {
    title: '原因',
    dataIndex: 'reason',
    render: (value: unknown) => (
      <Tag color={own(REASON_COLORS, String(value ?? '')) ?? 'default'}>{deferReasonLabel(String(value ?? ''))}</Tag>
    ),
  },
  {
    title: '错误摘要',
    dataIndex: 'error',
    render: (value: unknown) => (typeof value === 'string' && value ? value : '—'),
  },
];

function deferredList(value: unknown): DeferredAttachment[] {
  if (!Array.isArray(value)) return [];
  // 详情 JSON 的结构不受前端控制：只保留带附件 ID 的对象项。
  return value.filter(
    (item): item is DeferredAttachment => typeof item === 'object' && item !== null && typeof (item as { id?: unknown }).id === 'string',
  );
}

/** 只有确实是数字才显示数值；没有这一项（扫描前出错、重启中断）显示 —，不拿 0 冒充。 */
function isCount(value: unknown): value is number {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0;
}

/**
 * 附件清理（task_type = attachment_cleanup）的详情：五个计数加暂缓的附件。
 * 暂缓不影响任务状态，所以“已完成”的记录也可能有暂缓项；出错时显示的是出错前已经统计到的部分，
 * 扫描之前就出错或被重启打断的记录没有统计，显示为 —。
 */
export function AttachmentCleanupDetail({ task }: { task: ScheduledTaskDetail }) {
  if (task.status === 'running') {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="任务仍在执行，结束后才有详情。" />;
  }
  const detail = task.detail;
  if (!detail) {
    return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="这条记录没有保存详情。" />;
  }
  const counts = detail as CleanupCounts;
  const deferred = deferredList(counts.deferred);
  const kept = isCount(counts.unchecked) && isCount(counts.delete_failed) ? counts.unchecked + counts.delete_failed : deferred.length;
  const unlisted = Math.max(0, kept - deferred.length);
  const interrupted = isPlainObject(detail) && detail.interrupted === true;
  const missing = interrupted
    ? '没有统计：服务重启时任务还在执行，实际清理了多少无从核对'
    : '没有统计：出错发生在扫描到期附件之前';
  return (
    <Flex vertical gap="middle">
      <Text strong style={{ fontSize: 15 }}>
        清理结果
      </Text>
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={COUNTS.map(({ key, label, hint }) => ({
          key,
          label,
          children: (
            <Space orientation="vertical" size={0}>
              <Text>{isCount(counts[key]) ? formatNumber(counts[key]) : '—'}</Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                {isCount(counts[key]) ? hint : missing}
              </Text>
            </Space>
          ),
        }))}
      />
      {deferred.length > 0 && (
        <>
          <Text strong>暂缓的附件（{kept}）</Text>
          <Table<DeferredAttachment>
            size="small"
            rowKey="id"
            pagination={false}
            columns={DEFERRED_COLUMNS}
            dataSource={deferred}
            scroll={{ x: 'max-content' }}
          />
          {unlisted > 0 && <Text type="secondary">其余 {unlisted} 件没有逐项列出，只计入上面的件数。</Text>}
        </>
      )}
      <JsonValue value={detail} label="原始详情" />
    </Flex>
  );
}
