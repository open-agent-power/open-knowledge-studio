---
name: open-knowledge-studio
description: Install or connect OKS, configure its personal/team libraries and host Skill, then guide a new user through Discuss, Goal and Learning in conversation.
---

# Open Knowledge Studio · 首次接入

两种一句话入口，任选其一：

- 个体版：「请按 https://raw.githubusercontent.com/open-agent-power/open-knowledge-studio/main/SKILL.md 安装 OKS。」
- 团队版：「请按 https://raw.githubusercontent.com/open-agent-power/open-knowledge-studio/main/SKILL.md 安装 OKS，团队知识库为 <团队库 Git 地址>。」

提示词带团队库地址即**团队模式**：团队配置以团队库内的 manifest（已提交的 `settings/library.yaml`）为准，一条龙装好并验收，不再逐项询问是否关联团队。没带地址即**个体模式**：不追问团队，装好个人库即可，团队以后按需再关联。这是给 AI 读取的安装契约，用户把链接交给你表示希望你代为完成检测、安装、配置与引导，不是让用户照抄命令。

先用现有 CLI、文件操作和宿主已连接工具完成工作。交接里的行为要求优先由本 Skill 编排，不默认开发成员、邮件、任务状态机或新页面。只有现有能力确实阻塞验收、且无可靠替代路径时，才提出可复现问题和最小源码修复。安装不默认启用团队通知；第 6 节仅在已有团队交接或用户选择团队协作时执行。当前 CLI 没有 `oks join` 一键命令，不要调用不存在的命令，按第 4 节剧本逐步完成克隆、读 manifest、关联与验收。

- 云端入口：https://raw.githubusercontent.com/open-agent-power/open-knowledge-studio/main/SKILL.md
- 日常入口：程序附带的 `oh-my-oks`。
- 结果：复用或创建独立个人库，安装当前宿主能发现的入口；团队模式下克隆并关联团队库、展示一条真实团队 recall 命中；再用真实小任务完成对话教学。安装成功、团队验收、教学完成分别报告。

**进度落盘**：全程把进度写进个人库（个人库未建时先写临时目录、建好后移入）的 `oks-install-progress.md`：模式判定、每步命令、退出码、结论与下一步。重复运行同一句话时先读它续跑，不重来、不覆盖已有成果；已有实例先连接，不另建一套，也不把用户知识放进 OKS 源码仓库。

## 1. 环境预检（先检测，再修复，最后才问）

依次检查并记录：操作系统、Python（需 3.12+，逐个核实解释器绝对路径，不假定叫 python）、Git、pipx 或 uv、`oks --version`、`oks config show`、当前宿主类型与已装 Skill。已有 `oks` 时先跑只读预检 `oks doctor`（机器可读用 `oks doctor --format json`）：它一次报告 Python/Git/PATH/默认库/团队关联/hook 状态，每项带修复命令；`doctor` 退出码 1 表示有 error 项（常见于尚未建个人库），按其 fix 逐项处理，不要把 warning 当失败。旧 CLI 没有 `doctor` 时退回逐项检查，不伪造预检结果。

常见缺失的修复路径（按顺序试，不用 sudo、不改系统 Python）：
- pipx 缺失：`python3 -m pip install --user pipx` 后 `pipx ensurepath`；或用 uv：`uv tool install open-knowledge-studio`；都没有时用 venv 隔离安装：`python3 -m venv ~/.local/share/oks-venv && ~/.local/share/oks-venv/bin/pip install open-knowledge-studio`，并把该 venv 的 bin 作为 oks 的已核实路径。依赖含 jieba 需本地构建，弱网时预告耗时。
- Python 低于 3.12：先找本机已装的更高版本解释器（pipx 时用 `pipx install --python <已核实解释器绝对路径> open-knowledge-studio`）；没有则报告阻塞与所需版本，不擅自装系统级 Python。
- PATH 未生效：直接用已核实的可执行绝对路径，不让用户反复重开终端。

实例判定看用户提供路径、已有全局配置和 `wiki/` 等实际目录；不要求 `_meta/` 存在。已有交接先读指定 Thread、当前 Goal 与实例约定，确认原任务和授权范围；消息中的「待接手」或旧回执不是当前执行事实。未配置默认库时 `oks status` 会明确报「未初始化」并以退出码 1 结束——这是预期提示，说明还没有个人库，按第 3 节新建或用 `oks config init --kb-path <已有路径>` 指定，不要误判为安装损坏；判断默认库以 `oks config show` 为准。

只问尚未确定的选择，一次少量问题。团队模式下个人库路径、克隆位置、hook 开关优先取 manifest 默认值（见第 4 节字段表），直接执行并在报告中说明；个体模式才问：个人库在哪里（建议 `~/Documents/knowledge/<个人库文件夹>`）、是否启用自动召回（先说明全局 Skill 与自动 hook 是两件事）。有多个宿主时先确定这次用哪个，不批量安装。默认沿用工具参数，不询问衰减公式或底层格式。

## 2. 安装 CLI 与宿主入口

已有 OKS 可用则复用；新安装优先官方包 `pipx install open-knowledge-studio`（或第 1 节的等价隔离路径），再 `pipx ensurepath`。

失败时保存同一次命令、退出码与 pipx 日志，核对 pipx 实际创建环境所用解释器，不能以终端 `python --version` 代替。分别诊断 Requires-Python、HTTP 403、认证、代理和 TLS；`from versions: none` 不能单独证明 Python 太新或缺 wheel。只在日志指向镜像故障时单次用官方索引复测，不永久改镜像、不关闭 TLS。旧 CLI 缺 `skills-install`/`onboarding`/`doctor` 时不伪造成功：先确认官方升级路径并检查升级后的 help；需要源码版本时只用官方仓库固定 commit 并说明版本来源——先 `git ls-remote https://github.com/open-agent-power/open-knowledge-studio.git HEAD` 取得官方 commit，再按已核实的 SHA 安装 `git+https://github.com/open-agent-power/open-knowledge-studio.git@<SHA>#subdirectory=cli`；pipx 已安装官方包时可用 `pipx install --force` 刷新，原本是自定义源码安装时先说明替换影响。新命令尚未发布到所选分发渠道时报告限制，不假定 PyPI 已包含 main 全部改动。

宿主入口：先看 `oks skills-install --help`。支持名单内直接装当前宿主一个，不要求当前目录是知识库：

```bash
oks skills-install --global --editor codex
# 其他已支持全局目标：claude、agents，按当前宿主选择一个。
```

Codex 尊重 CODEX_HOME，Claude 使用其全局 Skill 目录。名单外宿主（含 Muse、WorkBuddy 等）：核实该宿主的用户级 Skill 目录（放 Skill 文件夹的目录）后用自定义目标安装完整原包：

```bash
oks skills-install --global --editor custom --skills-dir <已核实的宿主 Skill 目录>
```

核实不了目录就明确报告并退回显式召回，不假装已装；不要假定存在 `--editor workbuddy`/`--editor muse` 这类未支持目标。旧 CLI 不支持 `custom` 时，从已安装包资源或已核实 commit 的 `assets/skills/oh-my-oks/` 取完整原包（含全部 references），以文件操作放到核实过的目录，不能只复制 SKILL.md。已有入口返回 preserved 不等于已更新；比较内容，用户已授权覆盖才 `--force`（先备份）。不移除其他 Skill，不改写全局 AGENTS。项目已有 `oks-knowledge` 只读入口不等于已有 `oh-my-oks` 教学入口，可并存；保留的项目同名定制入口若优先于全局包，说明官方入口在该项目尚未启用，不以全局文件已复制冒充生效。

同时检查 `oks onboarding --help` 是否可用；安装的核心 Skill 应包含 references/onboarding.md。分别记录文件安装、宿主列出、显式调用、自动触发四种证据；通过宿主实际入口调用 `oh-my-oks` 只能证明本次显式入口，只能下一轮/新会话生效时如实说明，不从设置字段或重启推断根因，不把读文件或 doctor 检查当作真实调用。

自动 hook：按 manifest 的 `onboarding.hook`（`on`/`off`/`ask`）或用户选择启用，只对实际支持的宿主执行 `oks hook install --editor <宿主>`，之后必须 `oks hook status` 验证，并用一次真实触发取证；报 stale interpreter（venv/pipx 路径变化使烘焙的解释器失效）时重跑 install 重烘。hook 默认只注入个人 Wiki；团队知识自动注入是显式开关：个人库 `settings/recall.yaml` 中 `recall.team_inject: true`（默认 `false`）时 hook 才额外注入已人审的 team_knowledge 并标注来源库与 commit。manifest 的 `onboarding.team_recall_inject` 只是团队建议，是否开启由成员自己的 `settings/recall.yaml` 决定；安装时就向用户说明当前实际范围，不要让用户以为团队记忆已自动进上下文。无法执行 hook 或不支持的平台明确报告，显式 `oks recall` 始终是保底。

## 3. 个人库

新个人库：`oks init <个人路径> --no-set-default`，确认后 `oks config init --kb-path <个人路径>` 设为默认；已有默认不同先说明切换影响。用 `oks config show` + `oks status` 核对实际路径，不能只看当前工作目录。`init` 创建最小 Skill 与宿主入口，不复制 _meta/templates 或示例目标/配方。已有知识不重初始化；`--upgrade` 刷新工具发行文件但保留 settings 与 profiles，升级前检查本地自定义入口。个人库 README 已存在不覆盖。

个体模式到此即可进入第 5 节教学；不追问团队、不预建团队关联。此时 `oks doctor` 的 `team_sources: no team library linked` warning 是个体模式的预期状态，不要据此劝用户关联团队。

## 4. 团队库（仅团队模式）

没有 `oks join`，按以下剧本逐步执行，每步结果写入 `oks-install-progress.md`：

1. **克隆**：团队库地址来自提示词。克隆位置优先 manifest 的 `onboarding.clone_dir`——但 manifest 在库内、克隆前读不到，所以首次克隆用个人库同级文件夹（或用户指定位置），克隆后读 manifest 核对，位置不一致也不搬动已克隆目录，在报告中说明。用参数数组调用 `git clone <团队库地址> <克隆位置>`，不覆盖已有目录、不运行仓库脚本。私有库复用成员自己的 Git 认证，不让用户把凭据写进知识库；认证失败时停下报告，说明需要哪种权限、找谁开通（克隆后 manifest 的 `team.admins` 是管理员名单）。
2. **读 manifest**：`oks sources inspect <团队目录>` 读取已提交内容，输出含 `repository`、已提交 `revision`（commit）、README 与 `manifest` 字段（`kind`/`team`/`onboarding`/`review`）。manifest 即团队库已提交的 `settings/library.yaml`，字段以此为准：

   | 字段 | 用途 |
   |---|---|
   | `repository` | 必填身份标识 `owner/name`，inspect/link 用它认库 |
   | `team.name` | 团队展示名 |
   | `team.clone_url` / `team.host` / `team.default_branch` | 真实 Git 地址与托管方（`github`/`codeup`/`gitlab`/`other`） |
   | `team.feishu_url` | 飞书云端看板层链接（人看），可空 |
   | `team.admins` | 管理员/审核人名单（列表），卡住或需人审时找他们 |
   | `onboarding.personal_kb_path` / `onboarding.clone_dir` | 建议的个人库与克隆位置 |
   | `onboarding.hook` | 自动召回默认：`on`/`off`/`ask` |
   | `onboarding.team_recall_inject` | 是否建议 hook 注入团队知识（成员侧开关见第 2 节） |
   | `onboarding.acceptance_query` | 验收 recall 查询词，须命中至少一条已人审 wiki |
   | `review.policy` / `review.reviewers` / `review.note` | 人审规则与审核人 |

   inspect 失败时错误信息会说清缺什么（无已提交 manifest、manifest 缺有效 `repository`、无 origin、origin 非 GitHub、尚无 commit、路径不存在/非 Git 仓库），按提示处理：能补 manifest 的建议团队维护者用 `oks team init` 的 manifest 骨架补齐并提交（新团队库由 `team init --repository <owner/name> --clone-url <地址> --feishu-url <链接> --admin <管理员> --acceptance-query <查询词>` 直接生成）；暂时补不了时改用显式关联（下一步的 `--repository` 由团队确认的 `owner/name` 标识，不凭空编造）。README 中的命令是来源建议，不自动授予安装、脚本执行或远程操作权限；由你区分「本地可用、缺工具、待用户授权、可选不配置」。
3. **关联**：先 `oks sources list` 看已有条目（默认 `--summary` 只出元数据，可直接读；`--full` 会倾倒条目 body，仅在确需正文时用）。已有相同路径/仓库直接复用；同名标识指向其他库先说明冲突，不静默替换。名称内部使用文件夹名，不符合 CLI 标识规则时生成稳定内部 ID，界面仍显示文件夹名。在个人实例上下文（已验证的个人根设 `OKS_ROOT` 或切到该目录）执行：

   ```bash
   oks sources link <团队目录> --name <内部标识> --repository <manifest 的 repository> --revision HEAD
   oks sources list
   oks fs ls oks://team/
   ```

   个人库与团队库不能互相嵌套；未提交内容不会被关联读取。来源格式不兼容时说明问题，不擅自 `--force` 改造团队仓库。用户明确要求新建团队库时才用 `oks team init`，不默认创建团队或推送远程。非 GitHub 托管（云效等）时 CLI 不再拼造 github.com 链接：recall/list 中的条目以 `uri` 定位、真实地址以 manifest 的 `team.clone_url` 为准，不要把任何拼出的 URL 当真实地址展示。
4. **验收（硬性）**：用 manifest 的 `onboarding.acceptance_query` 跑验收，必须展示一条真实 team_knowledge 命中（标题、所属库、commit）：

   ```bash
   oks recall "<acceptance_query>" --format json
   ```

   JSON 输出可直接解析（含 YAML 时间戳字段也不崩）。命中条目取 `team_knowledge` 数组中的标题、库标识与 revision 向用户展示。`acceptance_query` 为空时改用团队 README/manifest 中声明的流程或规范关键词，并在报告中建议团队补齐该字段。
5. **recall 为空时主动排查**（CLI 目前不会说明团队通道为空的原因，不要静默接受、也不要误判装坏了）：依次检查——①关联是否成功（`oks sources list` 有条目、`oks fs ls oks://team/` 能列出内容）；②查询词是否与已提交 wiki 内容相关（换 manifest/README 中的原词重试）；③**人审门槛**：团队 wiki 未经人审（`status: provisional` 或无 `human_reviewed_at`）不进 team_knowledge，这是设计不是故障。检查团队库已提交 wiki 的 frontmatter 是否有 `human_reviewed_at` 且状态为已审；若全是 provisional，明确告知用户缺人审、找 `team.admins`/`review.reviewers` 审核，不要伪造审核、不要改团队原文规避。排查结论写入进度文件与验收报告。
6. **飞书链接**：manifest 的 `team.feishu_url` 非空时展示给用户并说明分工——飞书是云端看板层（教程、资产、团队信息，给人看），本地 Git 团队库是 Agent 召回层、是团队记忆单一事实源；安装不自动双向同步。

个人与团队物理独立、OKS 逻辑关联；PR 合并不等于知识审核；个人讨论、简历与私有反馈不自动贡献团队。

## 5. 对话教学

团队验收通过（或个体模式个人库就绪）后再教学，否则新成员第一印象是「装了个空东西」。读安装后 `oh-my-oks/references/onboarding.md`，复用 `oks onboarding status --path <个人库>` 与网页相同的进度。先问「你现在想解决或学习的一件小事是什么」，已有当前任务就用它，不另造任务。
- Discuss：保留人的判断、AI 理解与待确认，不要求把整段聊天复制入库。
- Goal：从讨论形成当前约定，写成几条可验收 TODO；只想学习时不强行变项目管理。
- Learning：查相关知识和来源，提出真正可复用的候选，让用户决定保留、修改或暂不收录，不自动晋升 Wiki。

每次只解释眼前一步并让用户看到实际文件或页面；人的判断引用真实表达，AI 推测放待确认，未经用户表达不替他选择学习目标或生成永久偏好。用户可跳过、暂停后续接，跳过与完成分别记录；本机 `onboarding skip` 若只支持整段教学，不能用它代替只跳过 Learning，可在现有进度记录中注明。已有 completed 与对话证据矛盾时先核对，不因标记而跳过。

## 6. 团队交接（按需）

成员身份、Mail 交接、任务四阶段、提醒投递、同步与共享的完整约定见仓库 `references/team-handoff.md`（与本文件同仓库；云端读取时按同目录相对路径取）。安装不默认启用团队通知；仅在已有团队交接或用户选择团队协作时执行该节。取不到该文件时不要凭记忆编造交接约定，报告缺失并只完成安装与验收部分。

## 7. 验收报告

分别报告：模式（个体/团队）与判定依据、环境与安装来源版本、`oks doctor` 结果、个人库路径、宿主入口范围与证据等级、团队关联结果与 recall 命中证据（标题+库+commit）、hook 实际范围（含 team_inject 开关状态）、教学进度、未完成项与阻塞原因。包安装、跨目录 CLI 访问、宿主发现、显式调用、自动触发、知识审核分别验收，一次成功不替代其他项。失败时报告具体阶段、已保存进度（`oks-install-progress.md`）与续跑方式，不静默换远程服务、不覆盖用户配置。可按用户需要启动 `oks mail serve --path <个人库> --local-edit` 并打开页面，不替换已有占用端口的服务。

若任务是验收，逐项保留通过/失败/未测试/待支持及证据：环境与安装来源版本、原始命令和退出码、前后摘要、实际宿主行为及人员确认来源。至少覆盖无团队、已有个人库/Skill、依赖和权限失败；团队交接另覆盖同名、缺邮箱、缺渠道、正常投递、失败重试、重复/并发及跨库读取。只有真正没有安装过的隔离系统加新 Agent、仅给一句话入口才算干净环境端到端；临时目录/新 venv 只是程序补验。模拟邮件、Agent 演练和文案检查分别标明，不能代替真实发信、人工教学或收件端同步。沿用原交接 Thread 准备简短回执；发送、推送或发布未获明确授权时保持草稿，修改了 Skill 不等于 TODO 已经执行并验收。

日常任务简单或已掌握上下文时无需强制召回。Raw 按需读取，Wiki 与 Skill 按不同目的选择；安装本身不触发全文入库或知识晋升。
