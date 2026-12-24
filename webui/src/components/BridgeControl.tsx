import { PlayCircleOutlined, ReloadOutlined } from '@ant-design/icons';
import { Alert, App, Button, Flex, Modal, Tag, Typography } from 'antd';
import { useState } from 'react';
import { api } from '../api';
import { useMutation, useRequest } from '../hooks';
import type { BridgeStatus } from '../types';
import { ActionErrorAlert } from './ConfigActions';
import { LoadError } from './layout';

const { Text } = Typography;

type BridgeAction = 'start' | 'restart';

/**
 * State of the bridge worker with the way to start or restart it. A restart makes the bridge re-read the saved
 * connection settings of every Bot; the management service itself stays up. Stopping cancels work that is still
 * under way, so the restart asks first and the backend refuses while tasks, result notices or attachments are
 * still being handled (it checks the saved configuration before it stops the running bridge).
 */
export function BridgeControl({
  pendingChanges,
  onApplied,
  onDismiss,
}: {
  /** Connection settings were saved that the bridge has not loaded yet. */
  pendingChanges: boolean;
  /** The bridge was started or restarted: the lists are stale and the pending notice is done. */
  onApplied: () => void;
  /** The pending notice was closed without restarting; the settings still apply at the next start. */
  onDismiss: () => void;
}) {
  const { message } = App.useApp();
  const status = useRequest((signal) => api.status({ signal }), []);
  const current = status.data;
  const running = current?.running === true;
  const [confirming, setConfirming] = useState(false);
  /** Executing tasks the queue lists, read when the confirmation opens; null while unknown. The backend also checks cancelling tasks, notices and attachments. */
  const [runningTasks, setRunningTasks] = useState<number | null>(null);
  const [checking, setChecking] = useState(false);
  const action = useMutation(async (kind: BridgeAction): Promise<BridgeStatus> =>
    kind === 'start' ? api.startBridge() : api.restartBridge(),
  );
  const busy = action.running || current?.busy === true;

  const openConfirm = (): void => {
    action.reset();
    setRunningTasks(null);
    setConfirming(true);
    setChecking(true);
    api
      .taskQueue({ page: 1, page_size: 1, state: 'running' })
      .then(
        (queue) => setRunningTasks(queue.total),
        () => setRunningTasks(null),
      )
      .finally(() => setChecking(false));
  };

  const closeConfirm = (): void => {
    if (action.running) return;
    setConfirming(false);
    action.reset();
  };

  const run = async (kind: BridgeAction): Promise<void> => {
    const result = await action.run(kind);
    // A failure keeps its reason on screen (and inside the dialog); the state is re-read either way.
    status.reload();
    if (!result.ok) return;
    setConfirming(false);
    action.reset();
    message.success(kind === 'start' ? '桥接已启动' : '桥接已重启，保存的连接信息已生效');
    onApplied();
  };

  const blocked = (runningTasks ?? 0) > 0;
  const startButton = (
    <Button type="primary" icon={<PlayCircleOutlined />} loading={action.running} disabled={busy} onClick={() => void run('start')}>
      启动桥接
    </Button>
  );
  const restartButton = (
    <Button icon={<ReloadOutlined />} loading={action.running} disabled={busy} onClick={openConfirm}>
      重启桥接
    </Button>
  );

  return (
    <Flex vertical gap="small" style={{ marginBottom: 16 }}>
      {status.error && <LoadError error={status.error} onRetry={status.reload} title="桥接状态读取失败" />}
      {!confirming && action.error ? (
        <ActionErrorAlert error={action.error} onClose={action.reset} title="桥接启停失败" />
      ) : current?.error ? (
        <Alert type="error" showIcon message="桥接启动或运行失败" description={current.error} />
      ) : null}
      {pendingChanges && (
        <Alert
          type="warning"
          showIcon
          closable
          onClose={onDismiss}
          message="机器人的连接信息已修改"
          description={
            running ? '这些修改要在重启桥接后才会生效；角色授权不需要重启。' : '桥接当前没有运行，这些修改在启动桥接后生效；角色授权已经生效。'
          }
          action={
            current && !status.error ? (
              running ? (
                <Button size="small" type="primary" loading={action.running} disabled={busy} onClick={openConfirm}>
                  应用并重启桥接
                </Button>
              ) : (
                <Button size="small" type="primary" loading={action.running} disabled={busy} onClick={() => void run('start')}>
                  应用并启动桥接
                </Button>
              )
            ) : undefined
          }
        />
      )}
      <Flex align="center" gap="small" wrap>
        <Tag color={running ? 'success' : 'default'}>
          {current ? (running ? '桥接运行中' : '桥接已停止') : status.loading ? '桥接状态读取中…' : '桥接状态未知'}
        </Tag>
        <Text type="secondary">
          {running
            ? '各机器人按桥接启动时读到的连接信息运行；重启会重新读取。'
            : current
              ? '启动后按已保存的账号配置连接各机器人，不用重启管理服务；管理服务下次启动时会自动恢复桥接。'
              : '读取不到桥接状态时无法启动或重启。'}
        </Text>
        {current && !status.error && !pendingChanges ? <>{running ? restartButton : startButton}</> : null}
      </Flex>
      <Modal
        open={confirming}
        title="重启桥接？"
        okText="重启"
        cancelText="取消"
        onOk={() => void run('restart')}
        onCancel={closeConfirm}
        confirmLoading={action.running}
        okButtonProps={{ disabled: checking || blocked }}
        cancelButtonProps={{ disabled: action.running }}
        closable={!action.running}
        maskClosable={false}
        keyboard={!action.running}
        destroyOnHidden
      >
        <Alert
          type={blocked ? 'warning' : 'info'}
          showIcon
          style={{ marginBottom: 16 }}
          message={
            checking
              ? '正在确认有没有任务在执行…'
              : blocked
                ? `任务队列里有 ${runningTasks} 个任务正在执行`
                : runningTasks === 0
                  ? '任务队列里当前没有执行中的任务'
                  : '未能确认有没有任务在执行'
          }
          description={
            blocked
              ? '重启会中断这些任务，后台会拒绝这次重启。请等任务结束后再试。'
              : '重启先检查已保存的配置，通过后才停掉正在运行的桥接并重新读取各机器人的连接信息，期间短暂停止接收消息。仍有任务在执行、结果通知或附件在投递时，后台会拒绝并说明原因。'
          }
        />
        {action.error && <ActionErrorAlert error={action.error} title="桥接重启失败" />}
      </Modal>
    </Flex>
  );
}
