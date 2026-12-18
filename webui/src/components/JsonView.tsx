import { Collapse, Typography } from 'antd';
import type { CSSProperties } from 'react';
import { isPlainObject } from '../format';

const { Text } = Typography;

const SECRET_KEY =
  /(^|_)(secret|password|passwd|token|api_key|apikey|access_key|private_key|client_secret|credential)s?$/i;

/** True for config keys whose values are credentials and must never be displayed. */
export function isSecretKey(key: string): boolean {
  if (/^has_/i.test(key) || /_env$/i.test(key) || /^env_/i.test(key)) return false;
  return SECRET_KEY.test(key);
}

/**
 * Defensive copy for display: credential-looking keys are replaced regardless of what the
 * backend sends. Everything else is rendered as text by React, never as HTML.
 */
export function sanitizeForDisplay(value: unknown, key = ''): unknown {
  if (typeof value === 'string') return isSecretKey(key) && value ? '[已隐藏]' : value;
  if (Array.isArray(value)) return value.map((item) => sanitizeForDisplay(item));
  if (isPlainObject(value)) {
    // fromEntries defines own properties, so a "__proto__" key from the API cannot touch the prototype.
    return Object.fromEntries(Object.entries(value).map(([name, item]) => [name, sanitizeForDisplay(item, name)]));
  }
  return value;
}

export function jsonText(value: unknown): string {
  try {
    return JSON.stringify(sanitizeForDisplay(value), null, 2) ?? String(value);
  } catch {
    return String(value);
  }
}

const JSON_STYLE: CSSProperties = {
  margin: 0,
  padding: '8px 12px',
  background: '#fafafa',
  border: '1px solid #f0f0f0',
  borderRadius: 6,
  fontFamily: 'ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace',
  fontSize: 12,
  lineHeight: 1.6,
  whiteSpace: 'pre',
  maxHeight: 400,
  overflow: 'auto',
};

/** Pretty JSON in a focusable, scrollable block; children are a plain string, so nothing is parsed as markup. */
export function JsonBlock({ value, sanitize = true }: { value: unknown; sanitize?: boolean }) {
  return (
    <pre className="json-block" style={JSON_STYLE} tabIndex={0}>
      {sanitize ? jsonText(value) : JSON.stringify(value, null, 2) ?? String(value)}
    </pre>
  );
}

/** Small payloads are shown directly; larger ones collapse behind an expandable header. */
export function JsonValue({
  value,
  label,
  defaultExpanded = false,
}: {
  value: unknown;
  label?: string;
  defaultExpanded?: boolean;
}) {
  const lines = jsonText(value).split('\n').length;
  if (!defaultExpanded && lines <= 12 && jsonText(value).length <= 400) return <JsonBlock value={value} />;
  return (
    <Collapse
      size="small"
      items={[
        {
          key: 'json',
          label: (
            <span>
              查看{label ? ` ${label} 的 ` : ' '}JSON
              <Text type="secondary" style={{ marginLeft: 8 }}>
                {lines} 行
              </Text>
            </span>
          ),
          children: <JsonBlock value={value} />,
        },
      ]}
      defaultActiveKey={defaultExpanded ? ['json'] : []}
    />
  );
}
