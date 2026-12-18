import { Button, Flex, Modal, Result, Skeleton, Space, Tag, Tooltip, Typography } from 'antd';
import { EyeOutlined, ReloadOutlined } from '@ant-design/icons';
import Markdown from 'react-markdown';
import remarkGfm from 'remark-gfm';
import type { Components } from 'react-markdown';
import { useState, type ReactNode } from 'react';
import { ApiError } from '../api';
import { useRequest } from '../hooks';

const { Text } = Typography;

/**
 * Read-only Markdown rendering for replies, prompts and style files.
 *
 * Safety: raw HTML is skipped, images are never fetched (only their alt text is shown) and
 * links stay plain text, so a preview can never navigate or load a remote resource.
 */
const MARKDOWN_COMPONENTS: Components = {
  a({ children }) {
    return <span className="md-plain-link">{children}</span>;
  },
  img({ alt }) {
    return <span className="md-image">〔图片：{alt?.trim() || '无描述'}〕</span>;
  },
  input({ type, checked }) {
    if (type !== 'checkbox') return null;
    return (
      <span className="md-task" aria-hidden="true">
        {checked ? '☑' : '☐'}
      </span>
    );
  },
  table({ children }) {
    return (
      <div className="md-table">
        <table>{children}</table>
      </div>
    );
  },
};

const REMARK_PLUGINS = [remarkGfm];

export function MarkdownView({ source, emptyText = '暂无内容' }: { source: string | null | undefined; emptyText?: string }) {
  if (!source || !source.trim()) return <Text type="secondary">{emptyText}</Text>;
  return (
    <div className="markdown-body">
      <Markdown remarkPlugins={REMARK_PLUGINS} skipHtml components={MARKDOWN_COMPONENTS}>
        {source}
      </Markdown>
    </div>
  );
}

/** Raw Markdown with a copy action that always copies the source string, never the rendered text. */
export function MarkdownBlock({
  label,
  source,
  empty = '暂无内容',
}: {
  label: string;
  source: string | null | undefined;
  empty?: string;
}) {
  const raw = source ?? '';
  const hasSource = raw.trim().length > 0;
  return (
    <div style={{ marginTop: 12 }}>
      <Flex align="center" justify="space-between" gap="small" wrap style={{ marginBottom: 4 }}>
        <Text type="secondary">{label}</Text>
        {hasSource ? (
          <Text type="secondary" copyable={{ text: raw, tooltips: ['复制原文 Markdown', '已复制'] }} style={{ fontSize: 12 }}>
            复制原文
          </Text>
        ) : null}
      </Flex>
      {hasSource ? (
        <div className="md-block">
          <MarkdownView source={raw} />
        </div>
      ) : (
        <Text type="secondary">{empty}</Text>
      )}
    </div>
  );
}

/** Monospace, copyable file path shown above a preview. */
export function SourcePath({ path }: { path: string }) {
  return (
    <Space size={4} wrap>
      <Text type="secondary">源文件</Text>
      <Text className="mono" copyable={{ text: path }} style={{ wordBreak: 'break-all' }}>
        {path}
      </Text>
    </Space>
  );
}

/** Which prompt the backend actually resolved: the configured one or the built-in rules. */
export function PromptSourceTag({ source }: { source: string }) {
  return source === 'custom' ? <Tag color="blue">自定义提示词</Tag> : <Tag>内置安全规则</Tag>;
}

interface PreviewDocument {
  markdown: string;
}

interface MarkdownPreviewButtonProps<T extends PreviewDocument> {
  /** Accessible name of the trigger and default modal title. */
  label: string;
  /** Modal title when it should name the record. */
  title?: string;
  /** Loads the document when the modal body mounts; a new request runs on every open. */
  load: (signal: AbortSignal) => Promise<T>;
  /** Extra header (path, source tag) derived from the loaded document. */
  renderMeta?: (document: T) => ReactNode;
  disabledReason?: string;
  emptyText?: string;
}

function PreviewBody<T extends PreviewDocument>({
  load,
  renderMeta,
  emptyText,
}: {
  load: (signal: AbortSignal) => Promise<T>;
  renderMeta?: (document: T) => ReactNode;
  emptyText?: string;
}) {
  const state = useRequest(load, []);
  if (state.error && !state.data) {
    const missing = state.error instanceof ApiError && state.error.status === 404;
    return (
      <Result
        status={missing ? '404' : 'error'}
        title={missing ? '预览内容不可用' : '预览加载失败'}
        subTitle={state.error.message}
        extra={
          <Button icon={<ReloadOutlined />} onClick={state.reload}>
            重试
          </Button>
        }
      />
    );
  }
  if (!state.data) return <Skeleton active paragraph={{ rows: 8 }} />;
  return (
    <Flex vertical gap="middle">
      <Flex align="center" justify="space-between" gap="small" wrap>
        <div>{renderMeta?.(state.data)}</div>
        <Text
          type="secondary"
          copyable={{ text: state.data.markdown, tooltips: ['复制原文 Markdown', '已复制'] }}
          style={{ fontSize: 12 }}
        >
          复制原文
        </Text>
      </Flex>
      <div className="markdown-preview-scroll">
        <MarkdownView source={state.data.markdown} emptyText={emptyText} />
      </div>
    </Flex>
  );
}

/**
 * Eye trigger that opens a bounded, read-only Markdown preview in a nested modal.
 * The body is mounted per open and destroyed after the close animation, so a new preview
 * always fetches fresh content and a slow response from a previous record is aborted.
 */
export function MarkdownPreviewButton<T extends PreviewDocument>({
  label,
  title,
  load,
  renderMeta,
  disabledReason,
  emptyText,
}: MarkdownPreviewButtonProps<T>) {
  const [open, setOpen] = useState(false);
  const [session, setSession] = useState(0);
  const disabled = Boolean(disabledReason);
  const trigger = (
    <Button
      type="text"
      size="small"
      icon={<EyeOutlined />}
      aria-label={label}
      aria-haspopup="dialog"
      disabled={disabled}
      onClick={() => {
        setSession((value) => value + 1);
        setOpen(true);
      }}
    />
  );
  return (
    <>
      <Tooltip title={disabledReason || label}>
        <span style={{ display: 'inline-flex' }}>{trigger}</span>
      </Tooltip>
      <Modal
        open={open}
        onCancel={() => setOpen(false)}
        destroyOnHidden
        footer={null}
        width={720}
        title={title ?? label}
        styles={{ body: { paddingTop: 8 } }}
      >
        <PreviewBody key={session} load={load} renderMeta={renderMeta} emptyText={emptyText} />
      </Modal>
    </>
  );
}
