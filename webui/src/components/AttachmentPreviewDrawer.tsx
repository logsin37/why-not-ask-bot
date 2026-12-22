import { DownloadOutlined, FullscreenExitOutlined, FullscreenOutlined, ReloadOutlined } from '@ant-design/icons';
import { Alert, Button, Descriptions, Drawer, Flex, Result, Skeleton, Tag, Tooltip, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import { ApiError, api, downloadAttachment, isAbortError } from '../api';
import { DESCRIPTION_STYLES } from '../components/ConfigView';
import { MarkdownView } from '../components/Markdown';
import { ChatTypeTag } from '../components/Tags';
import { formatDateTime } from '../format';
import { useRequest } from '../hooks';
import { ATTACHMENT_STATUS_TAGS, channelLabel, PREVIEW_KIND_LABELS } from '../labels';
import type { AttachmentRow } from '../types';

const { Text } = Typography;

type MediaKind = 'image' | 'video' | 'audio';

interface BlobState {
  url?: string;
  blob?: Blob;
  error?: Error;
  loading: boolean;
  reload: () => void;
}

/**
 * Loads attachment bytes through the authenticated API and exposes them as an object URL.
 * The URL is revoked as soon as the attachment changes, the request is retried or the component unmounts.
 */
function useAttachmentBlob(id: number | string): BlobState {
  const [state, setState] = useState<Omit<BlobState, 'reload'>>({ loading: true });
  const [attempt, setAttempt] = useState(0);
  const urlRef = useRef<string | undefined>(undefined);
  useEffect(() => {
    const controller = new AbortController();
    let active = true;
    setState({ loading: true });
    api.attachmentBlob(id, { signal: controller.signal }).then(
      (blob) => {
        if (!active) return;
        const url = URL.createObjectURL(blob);
        urlRef.current = url;
        setState({ loading: false, url, blob });
      },
      (error: unknown) => {
        if (!active || isAbortError(error)) return;
        setState({ loading: false, error: error instanceof Error ? error : new Error(String(error)) });
      },
    );
    return () => {
      active = false;
      controller.abort();
      if (urlRef.current) {
        URL.revokeObjectURL(urlRef.current);
        urlRef.current = undefined;
      }
    };
  }, [id, attempt]);
  return { ...state, reload: () => setAttempt((value) => value + 1) };
}

function formatBytes(size: number | undefined): string {
  if (typeof size !== 'number' || !Number.isFinite(size)) return '—';
  if (size < 1024) return `${size} B`;
  const units = ['KiB', 'MiB', 'GiB'];
  let value = size / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(value < 10 ? 1 : 0)} ${units[unit]}`;
}

function PreviewFailure({ error, onRetry }: { error: Error; onRetry: () => void }) {
  const gone = error instanceof ApiError && (error.status === 404 || error.status === 410);
  return (
    <Result
      status={gone ? '404' : 'warning'}
      title={gone ? '附件已过期或不存在' : '无法预览'}
      subTitle={error.message}
      extra={
        <Button icon={<ReloadOutlined />} onClick={onRetry}>
          重试
        </Button>
      }
    />
  );
}

/** Image, video or audio from a blob URL; anything the browser cannot decode falls back to a download hint. */
function Media({ row, kind }: { row: AttachmentRow; kind: MediaKind }) {
  const media = useAttachmentBlob(row.id);
  const [undisplayable, setUndisplayable] = useState(false);
  if (media.error) return <PreviewFailure error={media.error} onRetry={media.reload} />;
  if (!media.url) return <Skeleton active paragraph={{ rows: 6 }} />;
  const onError = () => setUndisplayable(true);
  const label = PREVIEW_KIND_LABELS[kind];
  return (
    <>
      {undisplayable && (
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={`浏览器无法显示这个${label}`}
          description="文件可能已损坏，或浏览器不支持这种编码。仍可下载后用本地软件打开。"
        />
      )}
      {!undisplayable && kind === 'image' && (
        <img className="attachment-media attachment-image" src={media.url} alt={row.name} onError={onError} />
      )}
      {!undisplayable && kind === 'video' && (
        <video className="attachment-media" src={media.url} controls preload="metadata" onError={onError} />
      )}
      {!undisplayable && kind === 'audio' && (
        <audio className="attachment-media" src={media.url} controls preload="metadata" onError={onError} />
      )}
      <Text type="secondary" style={{ fontSize: 12 }}>
        {formatBytes(media.blob?.size)}
        {media.blob?.type ? ` · ${media.blob.type}` : ''}
      </Text>
    </>
  );
}

/** Markdown renders without raw HTML or remote resources; every other text kind is shown as verbatim source. */
function TextPreview({ row, markdown }: { row: AttachmentRow; markdown: boolean }) {
  const state = useRequest((signal) => api.attachmentText(row.id, { signal }), [row.id]);
  if (state.error) return <PreviewFailure error={state.error} onRetry={state.reload} />;
  if (state.data === undefined) return <Skeleton active paragraph={{ rows: 8 }} />;
  if (markdown) return <MarkdownView source={state.data} emptyText="文件内容为空" />;
  if (!state.data) return <Text type="secondary">文件内容为空</Text>;
  return <pre className="text-block attachment-code">{state.data}</pre>;
}

function Preview({ row }: { row: AttachmentRow }) {
  switch (row.preview_kind) {
    case 'image':
    case 'video':
    case 'audio':
      return <Media row={row} kind={row.preview_kind} />;
    case 'markdown':
      return <TextPreview row={row} markdown />;
    case 'text':
      return <TextPreview row={row} markdown={false} />;
    default:
      return (
        <Alert
          type="info"
          showIcon
          message="这种类型的附件暂不支持在线预览"
          description="仍可通过右下角的下载按钮获取原文件。"
        />
      );
  }
}

function StatusDetail({ row }: { row: AttachmentRow }) {
  const spec = ATTACHMENT_STATUS_TAGS[row.status] ?? ATTACHMENT_STATUS_TAGS.error;
  return (
    <Flex vertical gap={4}>
      <div>
        <Tag color={spec.color}>{spec.text}</Tag>
      </div>
      {row.status === 'error' && <Text type="danger">{row.detail || '未记录具体原因。'}</Text>}
    </Flex>
  );
}

function copyable(value: string | null | undefined, mono = false) {
  if (!value) return '—';
  return (
    <Text className={mono ? 'mono' : undefined} copyable={{ text: value }} style={{ wordBreak: 'break-all' }}>
      {value}
    </Text>
  );
}

function Metadata({ row }: { row: AttachmentRow }) {
  return (
    <Descriptions
      bordered
      size="small"
      column={{ xs: 1, md: 2 }}
      styles={DESCRIPTION_STYLES}
      items={[
        { key: 'path', label: '相对附件路径', children: copyable(row.path, true), span: 2 },
        { key: 'chat_key', label: '会话标识', children: copyable(row.chat_key, true), span: 2 },
        { key: 'registered', label: '登记时间', children: formatDateTime(row.registered_at) },
        { key: 'size', label: '大小', children: `${formatBytes(row.size)} · ${row.mime || '—'}` },
        { key: 'status', label: '投递状态', children: <StatusDetail row={row} /> },
        { key: 'chat_id', label: '渠道会话 ID', children: copyable(row.chat_id, true) },
        { key: 'channel', label: '渠道', children: channelLabel(row.channel) },
        { key: 'account', label: 'Bot', children: row.account_id || '—' },
        { key: 'type', label: '会话类型', children: row.chat_type ? <ChatTypeTag chatType={row.chat_type} /> : '—' },
        { key: 'name', label: '会话名称', children: row.chat_name || '—' },
        ...(row.task_id ? [{ key: 'task', label: '任务编号', children: row.task_id }] : []),
      ]}
    />
  );
}

interface AttachmentDrawerProps {
  open: boolean;
  /** Last opened row; it stays while the drawer animates closed. */
  row: AttachmentRow | undefined;
  onClose: () => void;
}

/** Right-side preview drawer with a fullscreen toggle and a bottom-right download / close footer. */
export function AttachmentPreview({ open, row, onClose }: AttachmentDrawerProps) {
  const [fullscreen, setFullscreen] = useState(false);
  const [downloading, setDownloading] = useState(false);
  const [downloadError, setDownloadError] = useState<string | null>(null);
  const id = row?.id;
  useEffect(() => {
    setFullscreen(false);
    setDownloadError(null);
  }, [id]);

  const download = async () => {
    if (!row) return;
    setDownloading(true);
    setDownloadError(null);
    try {
      await downloadAttachment(row.id, row.name);
    } catch (error) {
      setDownloadError(error instanceof Error ? error.message : String(error));
    } finally {
      setDownloading(false);
    }
  };

  const fullscreenLabel = fullscreen ? '退出全屏' : '全屏';
  return (
    <Drawer
      open={open}
      onClose={onClose}
      destroyOnHidden
      size={fullscreen ? '100vw' : 760}
      title={
        <Text ellipsis style={{ maxWidth: 360 }} title={row?.name}>
          {row?.name ?? '附件'}
        </Text>
      }
      extra={
        <Tooltip title={fullscreenLabel}>
          <Button
            type="text"
            icon={fullscreen ? <FullscreenExitOutlined /> : <FullscreenOutlined />}
            aria-label={fullscreenLabel}
            onClick={() => setFullscreen((value) => !value)}
          />
        </Tooltip>
      }
      footer={
        <Flex justify="flex-end" gap="small">
          <Button icon={<DownloadOutlined />} loading={downloading} onClick={download}>
            下载
          </Button>
          <Button onClick={onClose}>关闭</Button>
        </Flex>
      }
    >
      {downloadError && (
        <Alert type="error" showIcon role="alert" style={{ marginBottom: 16 }} message="下载失败" description={downloadError} />
      )}
      {row && (
        <Flex vertical gap={16}>
          <Metadata row={row} />
          <div className={fullscreen ? 'attachment-stage attachment-stage-full' : 'attachment-stage'}>
            <Preview key={String(row.id)} row={row} />
          </div>
        </Flex>
      )}
    </Drawer>
  );
}
