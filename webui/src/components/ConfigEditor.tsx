import { Alert, AutoComplete, Form, Input, Modal, Space, Typography } from 'antd';
import type { Rule } from 'antd/es/form';
import type { ModalProps } from 'antd';
import type { ReactNode } from 'react';
import { CODE_MESSAGE, CODE_PATTERN } from '../configData';
import { ConfiguredTag } from './Tags';

const { Text } = Typography;

/** `baseUrl` as the backend accepts it: http(s), no credentials, query or fragment, no whitespace. */
function validBaseUrl(_rule: unknown, value: unknown): Promise<void> {
  let ok = false;
  if (typeof value === 'string' && value && !/\s/.test(value)) {
    try {
      const url = new URL(value);
      ok = (url.protocol === 'http:' || url.protocol === 'https:') && !url.username && !url.password && !url.search && !url.hash;
    } catch {
      ok = false;
    }
  }
  return ok ? Promise.resolve() : Promise.reject(new Error('须为 http:// 或 https:// 地址，不能带用户名、密码、查询参数、片段或空白'));
}

/** Platform ID as the backend accepts it (WeCom sender or chat ID): no space or control characters, at most 256 characters. */
export const PLATFORM_ID_PATTERN = /^[^\u0000-\u0020\u007f]+$/;
const PLATFORM_ID: Rule[] = [
  { pattern: PLATFORM_ID_PATTERN, message: '不能含空白或控制字符' },
  { max: 256, message: '最长 256 个字符' },
];

/**
 * Field rules shared by the configuration editors. They only catch the obvious mistakes; the
 * backend validates everything again and its message is shown when a request is refused.
 */
export const RULES = {
  /** WeCom sender or chat ID on its own, so it is required here. */
  platformId: [{ required: true, whitespace: true, message: '请填写 ID' }, ...PLATFORM_ID],
  /** A WeCom sender or chat ID inside a list or a table row, where another rule says whether it is required. */
  platformIdItem: PLATFORM_ID,
  /** `code` of every configuration item; it cannot be changed afterwards. */
  code: [{ required: true, whitespace: true, message: '请填写代码' }, { pattern: CODE_PATTERN, message: CODE_MESSAGE }],
  /** Display name: 1–80 characters. */
  name: [{ required: true, whitespace: true, message: '请填写名称' }, { max: 80, message: '最长 80 个字符' }],
  baseUrl: [{ required: true, whitespace: true, message: '请填写接口地址' }, { validator: validBaseUrl }],
  modelId: [{ required: true, whitespace: true, message: '请填写模型 ID' }, { pattern: /^[^\s]+$/, message: '不能含空白字符' }, { max: 200, message: '最长 200 个字符' }],
  botId: [{ required: true, whitespace: true, message: '请填写 BotID' }, { pattern: /^[^\s]+$/, message: '不能含空白字符' }, { max: 256, message: '最长 256 个字符' }],
  description: [{ required: true, whitespace: true, message: '请填写说明' }, { max: 500, message: '最长 500 个字符' }],
  /** Absolute path or `~` / `@system-temp`. */
  path: [{ required: true, whitespace: true, message: '请填写路径' }, { max: 4096, message: '最长 4096 个字符' }],
  /** OpenCode permission action name. */
  action: [{ required: true, whitespace: true, message: '请填写工具动作' }, { pattern: /^[a-zA-Z0-9_-]{1,160}$/, message: '只能用字母、数字、_ 和 -，最长 160 位' }],
  /** MCP actions are named `服务器_工具`. */
  mcpAction: [{ required: true, whitespace: true, message: '请填写 MCP 工具动作' }, { pattern: /^[a-zA-Z0-9_-]{1,160}$/, message: '只能用字母、数字、_ 和 -，最长 160 位' }, { pattern: /_/, message: 'MCP 动作形如 服务器_工具' }],
  pattern: [{ required: true, whitespace: true, message: '请填写匹配规则' }, { max: 512, message: '最长 512 个字符' }],
  /** Free optional text: at most 500 characters. */
  freeText: [{ max: 500, message: '最长 500 个字符' }],
  /** One of read / write. */
  modes: [{ required: true, type: 'array' as const, min: 1, message: '至少选择读取或写入' }],
  /** Seconds, above 0 and at most 120. */
  timeout: [{ required: true, message: '请填写超时' }, { type: 'number' as const, min: 1, message: '超时必须大于 0' }, { type: 'number' as const, max: 120, message: '超时不能超过 120 秒' }],
};

export interface EditorProps<T> {
  open: boolean;
  /** The record to change; `null` creates a new one. */
  editing: T | null;
  onClose: () => void;
  /** Called after the backend accepted the write. */
  onSaved: () => void;
}

interface EditorModalProps {
  open: boolean;
  title: ReactNode;
  onCancel: () => void;
  /** Asks the mounted form to validate and submit; the owner passes `form.submit`. */
  onOk: () => void;
  submitting: boolean;
  /** Last submit failure, shown inside the dialog so it is read next to the form. */
  error?: Error;
  okText?: ReactNode;
  width?: ModalProps['width'];
  /** Standing caveat of what this editor changes; `warning` only when something has to be done afterwards. */
  note?: ReactNode;
  noteType?: 'info' | 'warning';
  children: ReactNode;
}

/**
 * Dialog shared by the configuration editors. The body is destroyed after closing, so nothing
 * typed into it (above all a credential) survives into the next record.
 */
export function EditorModal({ open, title, onCancel, onOk, submitting, error, okText = '保存', width = 620, note, noteType = 'info', children }: EditorModalProps) {
  return (
    <Modal
      open={open}
      title={title}
      width={width}
      onCancel={() => {
        if (!submitting) onCancel();
      }}
      onOk={onOk}
      okText={okText}
      confirmLoading={submitting}
      okButtonProps={{ disabled: submitting }}
      cancelButtonProps={{ disabled: submitting }}
      closable={!submitting}
      maskClosable={false}
      keyboard={!submitting}
      destroyOnHidden
    >
      {note && <Alert type={noteType} showIcon message={note} style={{ marginBottom: 16 }} />}
      {error && (
        <Alert type="error" showIcon role="alert" message="保存失败" description={error.message} style={{ marginBottom: 16 }} />
      )}
      {children}
    </Modal>
  );
}

interface SecretFieldProps {
  name: string;
  label: ReactNode;
  /** Edit mode: whether a value is already stored. The value itself never reaches the console. */
  configured?: boolean;
  /** Create mode: nothing is stored yet and a value is mandatory. */
  required?: boolean;
  /** Replaces the message of the `required` rule, when this editor has a more specific reason. */
  requiredMessage?: string;
  /** Replaces the standing hint under the input, when this editor has a more specific reason. */
  extra?: ReactNode;
  /** Fields whose change re-validates this one, for a rule that depends on them (a new key after the address changed). */
  dependsOn?: string[];
  placeholder?: string;
}

/**
 * Write-only credential field. It is never prefilled: blank keeps the stored value and the tag
 * next to the label is the only thing said about that value.
 */
export function SecretField({ name, label, configured, required, requiredMessage, extra, dependsOn, placeholder }: SecretFieldProps) {
  const stored = configured === true;
  const editing = configured !== undefined;
  return (
    <Form.Item
      name={name}
      dependencies={dependsOn}
      label={
        <Space size={8}>
          {label}
          {editing && <ConfiguredTag ok={stored} />}
        </Space>
      }
      rules={required ? [{ required: true, whitespace: true, message: requiredMessage ?? '请填写这一项' }] : []}
      extra={extra ?? (stored ? '已保存的值不会显示。留空保持不变，填写新值会覆盖。' : editing ? '尚未保存，留空则不设置。' : undefined)}
    >
      <Input.Password autoComplete="new-password" placeholder={placeholder ?? (stored ? '已保存，留空则不修改' : '请输入')} />
    </Form.Item>
  );
}

export interface Suggestion {
  value: string;
  label: ReactNode;
  /** Extra text matched by the filter, such as a description. */
  search?: string;
  /** Listed but not selectable, with the reason in the label; a typed value is still accepted. */
  disabled?: boolean;
}

/**
 * Keeps an already selected code selectable when the loaded list does not contain it (removed
 * meanwhile, or beyond the loaded page), so saving never silently drops it.
 */
export function withMissing(options: Suggestion[], current: string | null | undefined): Suggestion[] {
  if (!current || options.some((option) => option.value === current)) return options;
  return [{ value: current, label: <Text type="danger">{current}（不在已加载的列表里）</Text> }, ...options];
}

/** Two-line option: a title and a secondary line. */
export function optionLabel(title: ReactNode, detail?: ReactNode): ReactNode {
  return (
    <div>
      <Text>{title}</Text>
      {detail ? (
        <Text type="secondary" ellipsis style={{ display: 'block', maxWidth: 360, fontSize: 12 }}>
          {detail}
        </Text>
      ) : null}
    </div>
  );
}

interface SuggestSelectProps {
  id?: string;
  value?: string;
  onChange?: (value: string | undefined) => void;
  /** Called with the whole suggestion when the user picks one from the list. */
  onPick?: (option: Suggestion) => void;
  options: Suggestion[];
  placeholder?: string;
  disabled?: boolean;
  /** Whether the value can be cleared; off for fields the backend requires. */
  allowClear?: boolean;
  /** One line under the input, typically saying where the suggestions come from. */
  hint?: ReactNode;
}

/**
 * Text input with suggestions: the user may pick a listed value or type one that is not listed,
 * so a missing or incomplete list never blocks manual entry.
 */
export function SuggestSelect({ id, value, onChange, onPick, options, placeholder, disabled, allowClear = true, hint }: SuggestSelectProps) {
  return (
    <Space orientation="vertical" size={4} style={{ width: '100%' }}>
      <AutoComplete
        id={id}
        value={value}
        onChange={(next) => onChange?.(next || undefined)}
        onSelect={(next: string) => {
          const option = options.find((item) => item.value === next && !item.disabled);
          if (option) onPick?.(option);
        }}
        options={options.map((option) => ({ value: option.value, label: option.label, disabled: option.disabled }))}
        filterOption={(input, option) => {
          const needle = input.trim().toLowerCase();
          if (!needle) return true;
          // The option is whatever the list produced; a row without a code must not crash the page.
          const text = String(option?.value ?? '');
          const match = options.find((item) => item.value === option?.value);
          return text.toLowerCase().includes(needle) || Boolean(match?.search?.toLowerCase().includes(needle));
        }}
        placeholder={placeholder}
        disabled={disabled}
        allowClear={allowClear}
        style={{ width: '100%' }}
      />
      {hint && (
        <Text type="secondary" style={{ fontSize: 12 }}>
          {hint}
        </Text>
      )}
    </Space>
  );
}
