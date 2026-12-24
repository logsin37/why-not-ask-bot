import { MinusCircleOutlined, PlusOutlined } from '@ant-design/icons';
import { App, Button, Flex, Form, Input, Select, Switch, Typography } from 'antd';
import type { Rule } from 'antd/es/form';
import { useEffect, useMemo } from 'react';
import { api } from '../api';
import { EditorModal, EditorProps, RULES, SecretField } from './ConfigEditor';
import { accountDefaultRole, accountRoles, promptScene } from '../configData';
import { useMutation } from '../hooks';
import { CHANNEL_LABELS } from '../labels';
import type {
  AccountConfig,
  AccountCreateInput,
  AccountSaved,
  IntentReviewerConfig,
  PromptConfig,
  RoleConfig,
  WecomIdentity,
} from '../types';

const { Text } = Typography;

/** `名称（代码）`, or the code alone when the name is missing or the same. */
function titled(code: string, name?: string | null): string {
  return name && name !== code ? `${name}（${code}）` : code;
}

/** The scene of the prompts a Bot's reply style is chosen from. */
const REPLY_STYLE_SCENE = 'reply_style';

/** Select options of referenced codes; a stored code missing from the loaded list stays selectable, flagged. */
function refOptions(items: Array<{ code: string; name: string }>, current: string | null | undefined) {
  const options = items.map((item) => ({ value: item.code, label: titled(item.code, item.name) }));
  return current && !items.some((item) => item.code === current)
    ? [...options, { value: current, label: <Text type="danger">{current}（不在已加载的列表里）</Text> }]
    : options;
}

/** What the page does after an account was saved. */
export interface AccountSaveOutcome {
  /**
   * Connection settings the bridge reads at start were added or changed, so they apply only after the bridge
   * is (re)started. A role-only save leaves it false: roles apply at once.
   */
  connectionChanged: boolean;
  /** The bridge is running, so those settings apply only after a restart; false means the next start picks them up. */
  restartRequired: boolean;
}

/** The save outcome of any account write response, also the one made by the enable / disable switch. */
export function outcomeOf(saved: AccountSaved): AccountSaveOutcome {
  return { connectionChanged: saved.connectionChanged ?? saved.restartRequired ?? false, restartRequired: saved.restartRequired ?? false };
}

/** `all` edits the whole account; `roles` only the available roles and the default role; `review` only the default reviewer and the reply style prompt. */
export type AccountSection = 'all' | 'roles' | 'review';

/** One row of a name mapping: a platform ID and the name shown for it. */
interface NameRow {
  id: string;
  name: string;
}

interface AccountFormValues {
  code: string;
  name: string;
  channel: string;
  botId: string;
  enabled: boolean;
  secret?: string;
  externalTenant?: string;
  mentionPrefix?: string;
  defaultReviewerCode?: string;
  replyStylePromptCode?: string;
  taskDelegates?: string[];
  userNames?: NameRow[];
  groupNames?: NameRow[];
  wecomIdentity?: Partial<WecomIdentity>;
  defaultRole?: string;
  roles: string[];
}

type MappingName = 'userNames' | 'groupNames';

type GrantInput = Pick<AccountCreateInput, 'defaultRole' | 'roles'>;

/** The default reviewer and the reply style prompt: both apply at once, without a bridge restart. */
type ReviewInput = Pick<AccountCreateInput, 'defaultReviewerCode' | 'replyStylePromptCode'>;

/**
 * The fields the full editor sets besides identity (`code`, `channel`, `name`, `botId`): the grant, the review
 * settings and the connection settings. `secret` is only sent when typed, so a blank field leaves the stored one as it is.
 */
type ConnectionInput = GrantInput & ReviewInput &
  Pick<AccountCreateInput, 'enabled' | 'secret' | 'externalTenant' | 'mentionPrefix' | 'taskDelegates' | 'userNames' | 'groupNames' | 'wecomIdentity'>;

const CHANNEL_OPTIONS = Object.entries(CHANNEL_LABELS).map(([value, label]) => ({ value, label }));

const optional = (value?: string): string | null => value?.trim() || null;

/** Platform IDs (senders, chats, delegates) as the backend accepts them: no space or control characters. */
const PLATFORM_ID_PATTERN = /^[^\u0000-\u0020\u007f]+$/;

/** No control character: C0, DEL and C1, nor the line and paragraph separators. */
const NO_CONTROL = /^[^\u0000-\u001f\u007f-\u009f\u2028\u2029]*$/;

/** Name mapping rows as the API takes them. Incomplete or duplicated rows are stopped by the form first. */
function mapping(rows?: NameRow[]): Record<string, string> {
  const result: Record<string, string> = {};
  for (const row of rows ?? []) {
    const id = row?.id?.trim();
    const name = row?.name?.trim();
    if (id && name) result[id] = name;
  }
  return result;
}

/** The stored mapping as editable rows. */
function rowsOf(values?: Record<string, string> | null): NameRow[] {
  return Object.entries(values ?? {}).map(([id, name]) => ({ id, name }));
}

/**
 * A name mapping (`userNames` / `groupNames`) as rows that can be added and removed: an ID and the name
 * shown for it. No row means an empty mapping.
 */
function MappingField({ name, label, idLabel, addText, hint }: { name: MappingName; label: string; idLabel: string; addText: string; hint: string }) {
  const form = Form.useFormInstance<AccountFormValues>();
  const idRules: Rule[] = [
    { required: true, whitespace: true, message: `请填写${idLabel}` },
    ...RULES.platformIdItem,
    // One ID maps to one name: a duplicated row is pointed out before it could silently replace another.
    ({ getFieldValue }) => ({
      validator: (_rule, value: string | undefined) => {
        const rows: NameRow[] = getFieldValue(name) ?? [];
        const id = value?.trim();
        return id && rows.filter((row) => row?.id?.trim() === id).length > 1 ? Promise.reject(new Error(`${idLabel}重复`)) : Promise.resolve();
      },
    }),
  ];
  return (
    <div>
      <Text strong>{label}</Text>
      <Text type="secondary" style={{ marginLeft: 8, fontSize: 12 }}>
        {hint}
      </Text>
      <div style={{ marginTop: 8 }}>
        <Form.List name={name}>
          {(fields, { add, remove }) => (
            <>
              {fields.map((field) => (
                <Flex key={field.key} gap={8} align="flex-start">
                  <Form.Item name={[field.name, 'id']} style={{ flex: 1, marginBottom: 8 }} rules={idRules}>
                    <Input placeholder={idLabel} maxLength={256} />
                  </Form.Item>
                  <Form.Item
                    name={[field.name, 'name']}
                    style={{ flex: 1, marginBottom: 8 }}
                    rules={[
                      { required: true, whitespace: true, message: '请填写显示名' },
                      { max: 80, message: '最长 80 个字符' },
                      { pattern: NO_CONTROL, message: '不能含控制字符' },
                    ]}
                  >
                    <Input placeholder="显示名" maxLength={80} />
                  </Form.Item>
                  <Button type="text" aria-label="删除这一行" icon={<MinusCircleOutlined />} onClick={() => remove(field.name)} style={{ marginTop: 4 }} />
                </Flex>
              ))}
              <Button type="dashed" block icon={<PlusOutlined />} onClick={() => add()}>
                {addText}
              </Button>
            </>
          )}
        </Form.List>
      </div>
    </div>
  );
}

interface AccountEditorProps extends Omit<EditorProps<AccountConfig>, 'onSaved'> {
  section: AccountSection;
  roles: RoleConfig[];
  reviewers: IntentReviewerConfig[];
  prompts: PromptConfig[];
  onSaved: (outcome: AccountSaveOutcome) => void;
}

export function AccountEditor({ open, editing, section, roles, reviewers, prompts, onClose, onSaved }: AccountEditorProps) {
  const { message } = App.useApp();
  const [form] = Form.useForm<AccountFormValues>();
  const enabled = Form.useWatch('enabled', form) ?? editing?.enabled ?? false;
  const save = useMutation(async (values: AccountFormValues): Promise<AccountSaveOutcome> => {
    const grant: GrantInput = { defaultRole: values.defaultRole ?? null, roles: values.roles ?? [] };
    const review: ReviewInput = { defaultReviewerCode: values.defaultReviewerCode ?? null, replyStylePromptCode: values.replyStylePromptCode ?? null };
    let saved;
    if (editing && section === 'roles') {
      // The role section sends only the grant; everything else is left as it is.
      saved = await api.updateAccount(editing.code, grant);
    } else if (editing && section === 'review') {
      // Likewise the review section sends only its two fields.
      saved = await api.updateAccount(editing.code, review);
    } else {
      const delegates = [...new Set((values.taskDelegates ?? []).map((item) => item.trim()).filter(Boolean))];
      // The identity CLI is enabled by its directory: blank clears it, the command falls back to wecom-cli.
      const configDir = values.wecomIdentity?.configDir?.trim();
      // Blank keeps the stored secret: the field is left out of the body entirely.
      const secret = values.secret?.trim();
      const connection: ConnectionInput = {
        ...grant,
        ...review,
        enabled: values.enabled === true,
        ...(secret ? { secret } : {}),
        externalTenant: optional(values.externalTenant),
        mentionPrefix: optional(values.mentionPrefix),
        taskDelegates: delegates,
        userNames: mapping(values.userNames),
        groupNames: mapping(values.groupNames),
        wecomIdentity: configDir ? { cli: values.wecomIdentity?.cli?.trim() || 'wecom-cli', configDir } : null,
      };
      const identity = { name: values.name.trim() };
      if (editing) {
        // BotID never changes once the account exists, so it is not sent.
        saved = await api.updateAccount(editing.code, { ...connection, ...identity });
      } else {
        saved = await api.createAccount({
          ...connection,
          ...identity,
          code: values.code.trim(),
          channel: values.channel,
          botId: values.botId.trim(),
        });
      }
    }
    // The backend compared the stored rows: only a change to what the bridge reads at start needs a (re)start.
    return outcomeOf(saved);
  });
  const { reset } = save;
  useEffect(() => {
    if (open) reset();
  }, [open, reset]);

  const submit = async (values: AccountFormValues): Promise<void> => {
    const result = await save.run(values);
    if (!result.ok) return;
    form.resetFields();
    const code = editing?.code ?? values.code.trim();
    const what =
      section === 'roles'
        ? `${code} 的角色授权已保存，即时生效`
        : section === 'review'
          ? `${code} 的默认审核器和回复风格已保存，即时生效`
          : editing
            ? `机器人 ${code} 已保存`
            : `机器人 ${code} 已创建`;
    const { connectionChanged, restartRequired } = result.value;
    const effect = !connectionChanged ? '' : restartRequired ? '，重启桥接后生效' : '，启动桥接后生效';
    message.success(`${what}${effect}`);
    onClose();
    onSaved(result.value);
  };

  // A role granted earlier but missing from the loaded list stays selectable, flagged.
  const options = useMemo(() => {
    const known = new Set(roles.map((role) => role.code));
    const listed = roles.map((role) => ({ value: role.code, label: titled(role.code, role.name) }));
    const granted = new Set(editing ? [...accountRoles(editing), accountDefaultRole(editing) ?? ''] : []);
    const missing = [...granted].filter((code) => code && !known.has(code)).map((code) => ({
      value: code,
      label: <Text type="danger">{code}（不在已加载的角色列表里）</Text>,
    }));
    return [...listed, ...missing];
  }, [roles, editing]);

  // Reviewers, and the prompts of the reply style scene, to choose from.
  const reviewerOptions = useMemo(() => refOptions(reviewers, editing?.defaultReviewerCode), [reviewers, editing?.defaultReviewerCode]);
  const styleOptions = useMemo(
    () => refOptions(prompts.filter((prompt) => promptScene(prompt) === REPLY_STYLE_SCENE), editing?.replyStylePromptCode),
    [prompts, editing?.replyStylePromptCode],
  );

  const roleFields = (
    <>
      <Form.Item
        name="defaultRole"
        label="默认角色"
        dependencies={['roles']}
        rules={[
          ({ getFieldValue }) => ({
            validator: (_rule, value: string | undefined) =>
              !value || (getFieldValue('roles') as string[] | undefined)?.includes(value)
                ? Promise.resolve()
                : Promise.reject(new Error('默认角色必须是该账号的可用角色之一')),
          }),
        ]}
        extra="没有单独指定角色的会话使用它；留空则只处理显式分配角色的会话。"
      >
        <Select allowClear showSearch optionFilterProp="label" options={options} placeholder="不设置默认角色" />
      </Form.Item>
      <Form.Item name="roles" label="可用角色" extra="会话角色和默认角色只能从这个列表里选择。角色在「角色」页维护。">
        <Select mode="multiple" showSearch optionFilterProp="label" options={options} placeholder="选择可以授予会话的角色" />
      </Form.Item>
    </>
  );

  const reviewFields = (
    <>
      <Form.Item
        name="defaultReviewerCode"
        label="默认审核器"
        extra="没有单独指定审核器的会话使用它。审核器在「意图审核器」页维护。"
      >
        <Select allowClear showSearch optionFilterProp="label" options={reviewerOptions} placeholder="不设置默认审核器" />
      </Form.Item>
      <Form.Item
        name="replyStylePromptCode"
        label="回复风格提示词"
        extra="场景为「回复风格」的提示词，在「提示词」页维护；留空则不附加回复风格。"
      >
        <Select allowClear showSearch optionFilterProp="label" options={styleOptions} placeholder="不附加回复风格" />
      </Form.Item>
    </>
  );

  const initialValues: Partial<AccountFormValues> = editing
    ? {
        code: editing.code,
        name: editing.name,
        channel: editing.channel,
        botId: editing.botId,
        enabled: editing.enabled,
        externalTenant: editing.externalTenant ?? '',
        mentionPrefix: editing.mentionPrefix ?? '',
        defaultReviewerCode: editing.defaultReviewerCode ?? undefined,
        replyStylePromptCode: editing.replyStylePromptCode ?? undefined,
        taskDelegates: editing.taskDelegates ?? [],
        userNames: rowsOf(editing.userNames),
        groupNames: rowsOf(editing.groupNames),
        wecomIdentity: { cli: editing.wecomIdentity?.cli ?? '', configDir: editing.wecomIdentity?.configDir ?? '' },
        defaultRole: accountDefaultRole(editing) ?? undefined,
        roles: accountRoles(editing),
      }
    : { channel: 'wecom', enabled: false, roles: [], taskDelegates: [], userNames: [], groupNames: [] };

  return (
    <EditorModal
      open={open}
      title={
        section === 'roles'
          ? `角色授权 · ${editing?.code ?? ''}`
          : section === 'review'
            ? `审核与回复 · ${editing?.code ?? ''}`
            : editing
              ? `编辑机器人 · ${editing.code}`
              : '新建机器人'
      }
      onCancel={onClose}
      onOk={() => form.submit()}
      submitting={save.running}
      error={save.error}
      width={680}
      note={
        section === 'roles'
          ? '角色的分配即时生效，不需要重启桥接。'
          : section === 'review'
            ? '默认审核器和回复风格提示词保存后即时生效，不需要重启桥接。'
            : '连接信息（Secret、启用状态、代管人、显示名、企微身份 CLI）在桥接启动时读取，修改后需重启桥接生效；角色授权、默认审核器和回复风格即时生效。BotID 创建后不可修改，换机器人请新建账号。留空的可选项会清空已保存的值，Bot Secret 留空则保持不变。'
      }
      noteType={section === 'roles' ? 'info' : 'warning'}
    >
      <Form form={form} layout="vertical" clearOnDestroy initialValues={initialValues} onFinish={submit}>
        {section === 'all' ? (
          <>
            <Form.Item name="code" label="账号代码" validateFirst rules={RULES.code} extra={editing ? undefined : '唯一标识，创建后不可修改。'}>
              <Input disabled={Boolean(editing)} placeholder="如 support-bot" />
            </Form.Item>
            <Form.Item name="name" label="名称" validateFirst rules={RULES.name}>
              <Input maxLength={80} />
            </Form.Item>
            <Form.Item name="channel" label="渠道" rules={[{ required: true, message: '请选择渠道' }]} extra="渠道创建后不可修改。">
              <Select options={CHANNEL_OPTIONS} disabled={Boolean(editing)} />
            </Form.Item>
            <Form.Item
              name="botId"
              label="BotID"
              validateFirst
              rules={RULES.botId}
              extra={editing ? '创建后不可修改；换机器人请新建账号。' : '企业微信智能机器人的 BotID，创建后不可修改。'}
            >
              <Input disabled={Boolean(editing)} />
            </Form.Item>
            <Form.Item name="enabled" label="启用" valuePropName="checked" extra="启用前需要填写 Bot Secret；停用的账号可以不填。启停在重启桥接后生效。">
              <Switch />
            </Form.Item>
            <SecretField
              name="secret"
              label="Bot Secret"
              configured={editing ? editing.hasSecret : undefined}
              // Enabling needs a secret. One stored earlier satisfies that (blank here keeps it), as does a disabled account.
              required={Boolean(enabled) && !editing?.hasSecret}
              requiredMessage="启用前请填写 Bot Secret"
            />
            <Form.Item
              name="externalTenant"
              label="企业备注（externalTenant）"
              validateFirst
              rules={[{ max: 200, message: '最长 200 个字符' }, { pattern: /^[^\u0000-\u001f\u007f]*$/, message: '不能含控制字符' }]}
            >
              <Input maxLength={200} />
            </Form.Item>
            <Form.Item
              name="mentionPrefix"
              label="群聊显示名前缀（mentionPrefix）"
              validateFirst
              rules={[{ pattern: /^$|^[@＠][^\r\n\u0000]+$/, message: '以 @ 或 ＠ 开头' }, { max: 128, message: '最长 128 个字符' }]}
            >
              <Input maxLength={128} placeholder="@智械" />
            </Form.Item>
            <Form.Item
              name="taskDelegates"
              label="任务代管人（taskDelegates）"
              extra="可以代发起人查询、续接任务的企业微信用户 ID；输入后回车添加。"
              rules={[({ getFieldValue }) => ({
                validator: (_rule, value: string[] | undefined) =>
                  (value ?? []).some((item) => !PLATFORM_ID_PATTERN.test(item))
                    ? Promise.reject(new Error('用户 ID 不能含空白或控制字符'))
                    : Promise.resolve(),
              })]
              }
            >
              <Select mode="tags" tokenSeparators={[',', ';', '\n']} placeholder="输入用户 ID 后回车" open={false} />
            </Form.Item>
            <MappingField
              name="userNames"
              label="发言人显示名（userNames）"
              idLabel="用户 ID"
              addText="添加发言人"
              hint="用户 ID → 名称：任务上下文里这样称呼发言人，查到企微登记资料时以登记资料为准。删光所有行即清空。"
            />
            <MappingField
              name="groupNames"
              label="群聊显示名（groupNames）"
              idLabel="群 ID"
              addText="添加群聊"
              hint="群 ID → 群名称：没有记录到群名时用它。删光所有行即清空。"
            />
            <Form.Item
              label="企微身份 CLI（wecomIdentity）"
              style={{ marginBottom: 8 }}
              extra="按 Bot 调用 wecom-cli 做人员登记时填写。授权目录留空即不启用；目录须是本机现有目录，且不能放在桥接数据目录或应用目录内。"
            >
              <Flex gap={8}>
                <Form.Item
                  name={['wecomIdentity', 'cli']}
                  noStyle
                  rules={[{ max: 4096, message: '最长 4096 个字符' }, { pattern: /^$|^[A-Za-z0-9_.-]+$|^\/[^\s]+$/, message: '填命令名（如 wecom-cli）或可执行文件的绝对路径' }]}
                >
                  <Input placeholder="wecom-cli" maxLength={4096} aria-label="wecom-cli 命令" />
                </Form.Item>
                <Form.Item name={['wecomIdentity', 'configDir']} noStyle rules={[{ max: 4096, message: '最长 4096 个字符' }, { pattern: NO_CONTROL, message: '不能含控制字符' }]}>
                  <Input placeholder="授权目录，如 ~/.wecom-cli" maxLength={4096} aria-label="wecom-cli 授权目录" />
                </Form.Item>
              </Flex>
            </Form.Item>
          </>
        ) : null}
        {section !== 'roles' ? reviewFields : null}
        {section !== 'review' ? roleFields : null}
      </Form>
    </EditorModal>
  );
}
