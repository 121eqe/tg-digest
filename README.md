# tg-digest：Telegram 频道新闻日报

订阅了一堆 Telegram 科技频道，同一条新闻被好几个频道重复发，还夹杂着不想看的广告和水贴？
tg-digest 每天把这些频道“昨天”的消息汇总成一份干净的日报，由你自己的 bot 推送给你。

```
📰 科技日报 · 2026-11-02（周一）

【AI】
1. 美团发布1.6万亿参数多模态大模型LongCat-2.5  查看
2. Anthropic更新使用政策禁止转售Claude访问权限  查看

【安全与隐私】
3. LXD/Incus曝出严重高危漏洞，官方敦促用户修复  查看
```

## 功能

- **采集**：用你自己的 Telegram 账号（Telethon）读取选中频道在指定日期 00:00–24:00 的消息，支持 Telegram 新的富文本帖子
- **筛选**：LLM 按你用大白话写的规则筛选——“不想看的内容”只删明确命中的，“一定要保留的内容”优先级更高（比如“虽然是促销但我想看”的那类）
- **起标题、分类**：每条新闻浓缩成 ≤30 字的中文标题，按你定义的分类分组
- **跨频道去重（必选）**：先按原文链接合并，再由 LLM 把不同频道报道的**同一事件**合并成一条；同一商家当天的多条补货/上新也会合并
- **推送**：每条新闻后有一个「查看」链接，跳到某个来源频道的原始帖子；按 Telegram 的实际计数规则分段，几十条新闻通常一条消息就能发完
- **网页控制面板**（简体中文）：填密钥、在网页上登录 Telegram、勾选频道、编辑筛选规则、拉取 LLM 模型列表、手动预览/推送、查看历史日报和被筛掉的消息、看日志
- **稳健性**：LLM 过载时自动退避重试，可配置备用模型自动切换；大面积失败时取消推送而不是发出半成品；单个频道出错只跳过它；定时推送失败会通过 bot 通知你；代理短暂断线时自动重连重试；高频频道可设每日处理上限

LLM 支持任何 OpenAI 兼容接口（DeepSeek、OpenAI、硅基流动、OpenRouter、自建 new-api / one-api、Ollama 等）。

## 部署（Docker）

适用于任何能跑 Docker 的 Linux 机器，包括 OpenWrt / iStoreOS 等软路由。

```bash
git clone https://github.com/121eqe/tg-digest.git
cd tg-digest
touch .env                 # 可选：也可以复制 .env.example 预填配置，首次启动时导入
docker compose up -d --build
```

打开 `http://<机器IP>:8686`，按页面提示操作：

1. 设置面板密码
2. 「设置」：填 Telegram API ID / Hash（在 <https://my.telegram.org> → API development tools 申请）、Bot Token（在 @BotFather 创建，**创建后先给 bot 发一次 /start**）、LLM 接口地址和 Key；可以点“拉取模型列表”选模型，点“发送测试消息”“测试 LLM”检查
3. 「概览」：输入手机号 → 在 Telegram App 里收到验证码 → 登录（开了两步验证的再输入密码）
4. 「频道」：勾选要汇总的频道
5. 「筛选规则」：写想保留的和不想看的内容
6. 「概览」：先点“预览（不推送）”，到「历史日报」看效果和被筛掉的消息；满意后每天定时自动推送

常用命令：

```bash
docker logs -f tg-digest                                  # 看日志
docker exec tg-digest python app.py --reset-password      # 忘记面板密码时清除，再打开网页重新设置
docker compose up -d --build                              # 更新代码后重新构建
```

## 网络与常见问题

- **访问 Telegram 需要代理时**：在「设置」里填 `socks5://IP:端口` 或 `http://IP:端口`。compose 默认用 `network_mode: host`，宿主机上的代理可以直接填 `127.0.0.1`。
- **国内机器构建慢**：`docker-compose.yml` 默认用清华 PyPI 镜像安装依赖；海外机器可以删掉 `PIP_INDEX_URL` 那一行。拉不到 `python:3.12-slim` 基础镜像时，可以先从可用的镜像源拉取，再 `docker tag` 成 `python:3.12-slim`，然后用 `COMPOSE_BAKE=false docker compose build --pull=false` 构建。
- **LLM 接口连不上**：如果 LLM 服务（比如 new-api）跑在同一台机器的 macvlan 网络里，宿主机是访问不到它的 macvlan IP 的，改用它在 bridge 网络里的 IP，或者给它映射一个宿主机端口。
- **接口地址只填到 `/v1`**，不要带 `/chat/completions`。
- **上游渠道限流（429）或没有可用渠道（503）**：在「设置 → LLM」里填一两个备用模型，主模型失败时会自动切换。
- **高频频道**：论坛转发类频道一天能发上千条，会拖慢甚至压垮 LLM，建议移除，或在「设置 → 高级」里调低“单个频道每天最多处理多少条”。

## 数据与隐私

- 所有配置、Telegram 登录状态、历史日报都保存在 `data/` 目录，备份它即可迁移。
- `data/user.session` 相当于你的 Telegram 登录凭证，**不要泄露，不要提交到 git**（已在 `.gitignore` 中排除）。
- 程序只读取频道消息，不发消息、不加频道。
- 面板密码只防同一网络里的其他人，**不要把面板端口暴露到公网**。

## 已知限制

- 一条消息里包含多条新闻（比如“早报”合集）时，只会生成一个标题。
- 去重只在同一天内进行，不会跨天合并。
- LLM 筛选有一定随机性，边界新闻偶尔一次保留、一次被删；被筛掉的内容都能在「历史日报」里查看，据此调整规则。
- 没有公开用户名的频道，「查看」链接是 `t.me/c/…` 格式，只有频道成员能打开。

## 许可证

[MIT](LICENSE)
