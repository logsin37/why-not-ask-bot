import { Alert, Card, Empty, Flex, Skeleton, Typography } from 'antd';
import { api } from '../api';
import { ConfigObject, ConfigSection, collectNotices, sectionError } from '../components/ConfigView';
import { LoadError, PageHeader, RefreshButton } from '../components/layout';
import { isPlainObject } from '../format';
import { useRequest } from '../hooks';
import { fieldLabel } from '../labels';
import type { SystemSettings } from '../types';

const { Text, Paragraph } = Typography;

function SettingsView({ data }: { data: SystemSettings }) {
  const notices = collectNotices(data);
  const paths = isPlainObject(data.paths) ? data.paths : null;
  const config = data.config;
  const sections: Array<[string, unknown]> = isPlainObject(config) ? Object.entries(config) : [];
  const configError = sectionError(config) ?? (typeof config === 'string' ? config : null);

  return (
    <Flex vertical gap="middle">
      {notices.map((notice, index) => (
        <Alert key={index} type="error" showIcon message="配置读取失败" description={notice} />
      ))}
      {configError && <Alert type="error" showIcon message="配置读取失败" description={configError} />}
      {data.configured === false && (
        <Alert
          type="warning"
          showIcon
          message="尚未检测到配置文件"
          description="请先在工作站的 config/accounts.yaml 中完成配置，再启动桥接。"
        />
      )}
      <Paragraph type="secondary">
        以下内容由后台从本机配置文件读取，密钥只显示是否已配置。修改配置请编辑 accounts.yaml，校验后重启桥接。
      </Paragraph>
      {paths && (
        <Card size="small" title="运行目录">
          <ConfigObject value={paths} />
        </Card>
      )}
      {sections.length === 0 && !configError && (
        <Card size="small">
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有可显示的配置" />
        </Card>
      )}
      {sections.map(([key, value]) => (
        <Card
          key={key}
          size="small"
          title={
            <span>
              {fieldLabel(key)}
              <Text type="secondary" code style={{ marginLeft: 8, fontSize: 12 }}>
                {key}
              </Text>
            </span>
          }
        >
          <ConfigSection fieldKey={key} value={value} heading={false} />
        </Card>
      ))}
    </Flex>
  );
}

export function SettingsPage() {
  const state = useRequest((signal) => api.systemSettings({ signal }), []);
  return (
    <>
      <PageHeader
        title="系统设置"
        description="本机配置的只读视图，按配置分组展示。"
        extra={<RefreshButton loading={state.loading} onClick={state.reload} />}
      />
      {state.error && <LoadError error={state.error} onRetry={state.reload} />}
      {state.data && <SettingsView data={state.data} />}
      {!state.data && state.loading && <Skeleton active paragraph={{ rows: 10 }} />}
      {!state.data && !state.loading && !state.error && <Empty description="暂无配置数据" />}
    </>
  );
}
