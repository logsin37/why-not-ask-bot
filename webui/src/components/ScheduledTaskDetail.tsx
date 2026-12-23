import { Alert, Descriptions, Flex, Typography } from 'antd';
import type { ComponentType } from 'react';
import { api } from '../api';
import { formatDateTime, formatDuration, isPlainObject, own } from '../format';
import { useRequest } from '../hooks';
import { scheduledTaskTypeLabel } from '../labels';
import type { ScheduledTaskDetail } from '../types';
import { AttachmentCleanupDetail } from './AttachmentCleanupDetail';
import { DESCRIPTION_STYLES } from './ConfigView';
import { detailPlaceholder } from './DetailDrawer';
import { JsonValue } from './JsonView';
import { ScheduledTaskStatusTag } from './Tags';

const { Text } = Typography;

type TaskDetailView = ComponentType<{ task: ScheduledTaskDetail }>;

/** 每种 task_type 一个详情组件；没有登记的类型退回未解析的 JSON 视图，不至于开不了详情。 */
const TASK_DETAIL_VIEWS: Record<string, TaskDetailView> = {
  attachment_cleanup: AttachmentCleanupDetail,
};

function UnknownTaskDetail({ task }: { task: ScheduledTaskDetail }) {
  return (
    <Flex vertical gap="small">
      <Text type="secondary">这种任务类型还没有专门的详情视图，下面是没有解析的记录详情。</Text>
      <JsonValue value={task.detail} label="详情" defaultExpanded />
    </Flex>
  );
}

/** 详情里由桥接写入的两个文字字段；结构不受前端控制，类型不对就当没有。 */
function text(detail: Record<string, unknown> | null, key: string): string | null {
  const value = isPlainObject(detail) ? detail[key] : null;
  return typeof value === 'string' && value ? value : null;
}

function elapsedSeconds(task: ScheduledTaskDetail): number | null {
  return typeof task.finished_at === 'number' && task.finished_at >= task.started_at ? task.finished_at - task.started_at : null;
}

/**
 * 定时任务记录的详情：各类型共用的摘要，加上按 task_type 选出的详情组件。
 * 摘要里的出错说明对每种类型都适用；类型组件负责各自的逐项结果。
 */
export function ScheduledTaskBody({ id }: { id: number }) {
  const state = useRequest((signal) => api.scheduledTask(id, { signal }), [id]);
  const placeholder = detailPlaceholder({ state, onRetry: state.reload, notFoundTitle: '未找到这条定时任务记录' });
  if (placeholder) return placeholder;
  const task = state.data!;
  // 按类型选详情组件；只认登记过的自有键，constructor、__proto__ 这类类型值不会落到 Object 原型上。
  const View = own(TASK_DETAIL_VIEWS, task.task_type) ?? UnknownTaskDetail;
  const error = text(task.detail, 'error');
  // 桥接下次启动时补记为错误的记录：结束时间只是那次启动的时间，实际何时停下不得而知。
  const interrupted = isPlainObject(task.detail) && task.detail.interrupted === true;
  const seconds = interrupted ? null : elapsedSeconds(task);
  return (
    <Flex vertical gap="large">
      {task.status === 'error' && error && (
        <Alert
          type="error"
          showIcon
          message="这次执行没有正常结束"
          description={
            interrupted
              ? `${error}。结束时间记的是桥接下次启动的时间。`
              : `${error}。完整报错见桥接日志，下面是出错前已经统计到的部分。`
          }
        />
      )}
      <Descriptions
        bordered
        size="small"
        column={{ xs: 1, md: 2 }}
        styles={DESCRIPTION_STYLES}
        items={[
          {
            key: 'task_id',
            label: '任务 ID',
            children: (
              <Text className="mono" copyable={{ text: task.task_id }} style={{ wordBreak: 'break-all' }}>
                {task.task_id}
              </Text>
            ),
          },
          { key: 'task_type', label: '任务类型', children: scheduledTaskTypeLabel(task.task_type) },
          { key: 'status', label: '状态', children: <ScheduledTaskStatusTag status={task.status} /> },
          { key: 'started_at', label: '开始时间', children: formatDateTime(task.started_at) },
          {
            key: 'finished_at',
            label: '结束时间',
            children: (
              <>
                {formatDateTime(task.finished_at)}
                {interrupted && (
                  <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
                    桥接重新启动时补记
                  </Text>
                )}
              </>
            ),
          },
          { key: 'elapsed', label: '耗时', children: formatDuration(seconds === null ? null : seconds * 1000) },
        ]}
      />
      <View task={task} />
    </Flex>
  );
}
