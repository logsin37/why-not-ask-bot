const $ = (id) => document.getElementById(id);
const basicAuth = document.querySelector('meta[name="bridge-auth"]').content === "basic";
const fragment = location.hash.slice(1);
if (fragment) {
  if (!basicAuth) sessionStorage.setItem("why-not-ask-bot-token", fragment);
  history.replaceState(null, "", "/");
}
if (basicAuth) sessionStorage.removeItem("why-not-ask-bot-token");
const token = sessionStorage.getItem("why-not-ask-bot-token");
let accounts = [];
let pending = false;
let running = false;
let exited = false;

async function request(path, body) {
  const headers = basicAuth ? {} : { Authorization: `Bearer ${token}` };
  const options = { headers, credentials: "same-origin" };
  if (body !== undefined) {
    options.method = "POST";
    headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  const response = await fetch(`/api/${path}`, options);
  if (response.status === 401) throw new Error(basicAuth
    ? "登录认证失败，请重新打开管理页并输入用户名和密码。"
    : "管理链接已失效，请重新运行 start.py 打开本机管理页。");
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `操作失败 (${response.status})`);
  return result;
}

function notice(message, error = false) {
  for (const id of ["notice", "feedback"]) {
    $(id).textContent = message;
    $(id).dataset.error = error;
  }
}

function selectAccount(id) {
  const account = accounts.find((item) => item.id === id);
  $("account_id").value = account?.id || "";
  $("account_id").readOnly = Boolean(account);
  $("bot_id").value = account?.bot_id || "";
  $("bot_id").readOnly = Boolean(account);
  $("secret").value = "";
  $("secret").placeholder = account?.has_secret ? "已配置；留空保留" : "填写企微 Bot Secret";
  $("enabled").checked = account?.enabled ?? true;
}

async function loadSettings(selected) {
  const config = await request("settings");
  for (const [key, value] of Object.entries(config.opencode)) $(key).value = value;
  $("base_url").value = config.classifier.base_url;
  $("model").value = config.classifier.model;
  $("api_key").value = "";
  $("api_key").placeholder = config.classifier.has_key ? "已配置；留空保留" : "填写审核接口密钥";
  $("login").checked = config.login;
  $("file").textContent = config.config_file;
  accounts = config.accounts;
  $("accounts").replaceChildren(new Option("新增账号", ""), ...accounts.map((account) =>
    new Option(`${account.id}${account.enabled ? "" : "（停用）"}`, account.id)));
  $("accounts").value = selected || accounts[0]?.id || "";
  selectAccount($("accounts").value);
}

function controls(busy = false) {
  for (const button of document.querySelectorAll("button")) button.disabled = pending || busy || exited;
  $("login").disabled = pending || busy || exited;
  $("start").disabled ||= running;
  $("stop").disabled ||= !running;
  $("save").disabled ||= running;
}

async function status() {
  if (exited) return;
  try {
    const state = await request("status");
    running = state.running;
    const detail = Object.entries(state.connected).map(([id, connected]) => `${id}：${connected ? "已认证" : "未连接"}`);
    $("status").textContent = [running ? "桥接运行中" : state.busy ? "正在处理…" : "桥接已停止", ...detail, state.error]
      .filter(Boolean).join(" · ");
    controls(state.busy);
  } catch (error) {
    $("status").textContent = `后台不可用：${error.message}`;
  }
}

function action(id, callback) {
  $(id).addEventListener(id === "login" ? "change" : "click", async () => {
    pending = true;
    controls();
    notice("处理中…");
    try {
      notice(await callback());
    } catch (error) {
      notice(error.message, true);
      if (id === "login") $(id).checked = !$(id).checked;
    } finally {
      pending = false;
      controls();
      await status();
    }
  });
}

$("accounts").addEventListener("change", () => selectAccount($("accounts").value));
action("save", async () => {
  const values = (...keys) => Object.fromEntries(keys.map((key) => [key, $(key).value.trim()]));
  const data = { classifier: values("base_url", "model", "api_key"),
    opencode: values("cli", "default_model") };
  const id = $("account_id").value.trim();
  if (id || $("bot_id").value || $("secret").value) {
    data.account = { ...values("bot_id", "secret"), id, enabled: $("enabled").checked };
  }
  await request("save", data);
  await loadSettings(id);
  return "配置已保存。可测试连接，或启动桥接。";
});
action("opencode", async () => {
  const result = await request("opencode", { cli: $("cli").value.trim() });
  $("models").replaceChildren(...result.models.map((model) => new Option(model, model)));
  if (!result.models.includes($("default_model").value)) $("default_model").value = "";
  return `OpenCode ${result.version} 已连接，加载了 ${result.models.length} 个模型选项。`;
});
action("classifier", async () => {
  await request("classifier", {});
  return "审核接口已连接，测试问答通过审核。";
});
action("wecom", async () => {
  await request("wecom", { account_id: $("accounts").value });
  return "企微长连接认证通过。";
});
action("start", async () => { await request("start", {}); return "桥接已启动，企微认证状态见下方。"; });
action("stop", async () => { await request("stop", {}); return "桥接已停止，可以修改配置。"; });
action("exit", async () => {
  await request("exit", {});
  exited = true;
  return "后台已退出。重新运行 start.py 可以打开管理页。";
});
action("login", async () => {
  const result = await request("login", { enabled: $("login").checked });
  $("login").checked = result.login;
  return result.login ? "已设置当前用户登录时启动。" : "已关闭登录自启。";
});

async function initialize() {
  try {
    if (!basicAuth && !token) throw new Error("请运行 start.py 打开本机管理页。");
    await loadSettings();
    $("panel").hidden = false;
    notice("管理页已连接。关闭浏览器不会停止桥接。");
    await status();
    setInterval(status, 2000);
  } catch (error) {
    notice(error.message, true);
  }
}

initialize();
