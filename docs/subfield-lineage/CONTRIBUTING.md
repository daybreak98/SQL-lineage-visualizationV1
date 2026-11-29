# 本目录的写作与推送约定

- 生效日期：2026-11-30
- 适用：所有往 `docs/subfield-lineage/` 提交文档的 agent / 同事
- 起因：一天内发生两次推送冲突（并发写入同一分支），且出现过一次「敏感内容已推上公开仓后才回滚」

---

## 1. 并发约定（最重要）

| 规则 | 说明 |
|---|---|
| **同一时间只允许一个 agent 写本分支** | 多人/多 agent 并行写会导致 rebase 冲突与内容互相覆盖 |
| **每次推送前必须先 `fetch` 并 rebase** | 今天两次冲突都是因为本地落后于远端 |
| **冲突时以远端为基底，重放自己的编辑** | 不要用「整文件覆盖」解决冲突（会丢掉别人的新增文档与索引行） |
| 若必须并行 | 按编号段分工：`0x-*`（缺口与方案）/ `1x-*`（缺陷实录）/ `P1-*`（根因） |

---

## 2. 文件命名与编号

```
00-index.md                    索引（唯一入口，必须与文件同步）
01-gaps-master.md              缺口总表（唯一缺口入口，G-xx）
P1-<主题>.md                   根因级结论（最高优先）
08/09-p0-*.md                  结构类 P0：现象实录 / 解法
11-functional-defects.md       功能与健壮性缺陷（F-xx）
06-min-cost-plan.md            目标 + 方案 + 排期
05-team-plan.md / 04-spec-fit.md / 07-llm-roi.md
0x-issue-ledger / recheck / remaining-issues   历史与过程记录
CONTRIBUTING.md                本文件
```

**新增文件必须做两件事**：

1. 编号取**下一个空位**（当前 `12` 起）
2. 在 `00-index.md` 的文档表里加一行（职责一句话）

---

## 3. 脱敏硬规则

**禁止出现**：

| 类别 | 例子（**本文不写具体值**） |
|---|---|
| 真实库 / 表 / 任务名 | 内网库名前缀、DWD 表名、DAG 名 |
| 评测集信息 | 评测表清单、表规模、收益数字 |
| 内部标识 | 赛题编号、内部文档链接、人员姓名 |
| 业务字段名 | 具体大字段名（用 `payload` / `big_json_a` 之类占位） |

示例中需要表名时，统一用 `db.src` / `db.mid` / `db.o` / `db.t` 占位。

### 扫描方式（不要把关键词写进仓库）

在本机 `/tmp` 或环境变量里准备一份关键词清单（**不提交**），然后：

```bash
cd docs/subfield-lineage
while read -r p; do
  n=$(grep -l -- "$p" *.md 2>/dev/null | wc -l | tr -d ' ')
  [ "$n" != "0" ] && echo "命中: $p -> $n 份"
done < /tmp/sanitize-patterns.txt
```

**为什么不在本文列出关键词**：一旦写入本文，扫描命令会把本文自身命中，形成噪音；更重要的是清单本身也是泄露源。

## 4. 证据口径（写文档时的三层标注）

| 标注 | 含义 | 要求 |
|---|---|---|
| **证据** | 代码可复现、行号可查 | 必须给文件 + 行号或函数名 |
| **实测** | 本次跑出来的数字 | 必须给样本量、方言、版本 |
| **推断** | 组织动因、外部原因 | **必须显式写「推断」**，不得与实测混排 |

**指标类结论的硬要求**：必须附**样本量**与**真值来源**。没有真值的，写「代理指标」并说明代理的是什么。

---

## 5. 安全不变式（任何文档都不得违反）

1. **「未使用」不得由「未知」推导**（漏报 = 事故）
2. `pruning_authorized` 恒为 `false`：文档只给候选，不给「可裁」的权威结论
3. 边界外的依赖一律进「待追踪」，按不可裁处理
4. 不得把「0 依赖」表述为「无消费」，除非链路闭合且已声明覆盖范围

---

## 6. 代码与实验边界

- **本分支只放文档**，不改仓库源码
- 实验一律在 `/tmp` 的 worktree 或副本里做，不污染主工作区
- 文档中引用的脚本路径若在 `/tmp`，需注明「临时，可能失效」

---

## 7. 提交信息格式

```
docs: <一句话结论>

<为什么要改：问题 → 依据 → 改动内容>
<关键数字：样本量 / 前后对比>

仅文档变更。
```

---

## 8. 推送方式（不落盘凭据）

```bash
git fetch origin "refs/heads/docs/subfield-ledger:refs/remotes/origin/docs/subfield-ledger" --force
git worktree add /tmp/docw origin/docs/subfield-ledger --detach
# 编辑 → commit
git -c credential.helper='!<gh 路径> auth git-credential' push origin HEAD:docs/subfield-ledger
git worktree remove /tmp/docw
```

**禁止**：把 token 写进 `git config` / `.git-credentials` / 提交信息。

---

## 9. 推送前自检（4 条，缺一不可）

```bash
# 1) 索引与文件同步
grep -oE '`[0-9A-Za-z_\-]+\.md`' 00-index.md | tr -d '`' | sort -u | while read f; do [ -f "$f" ] || echo "索引缺文件: $f"; done

# 2) 交叉引用无失效
for f in *.md; do
  for r in $(grep -oE '[0-9A-Za-z_-]+\.md' "$f" | grep -v '^\.' | sort -u); do
    [ -f "$r" ] || echo "$f -> $r 缺失"
  done
done

# 3) 脱敏（见 §3）

# 4) 无对已删除文件的残留引用
grep -rn "已删除文档的文件名" *.md   # 期望无输出
```

---

## 10. 一个反面案例（已发生，勿重演）

**2026-11-30**：文档含真实表名被推送到公开仓，之后删除分支并用脱敏版重建。

后果：分支历史里仍留有无脱敏提交（GitHub 上按 SHA 可达，直到平台回收），无法自动消除。

**教训**：脱敏不是"事后回滚"，是**推送前的一次扫描**。
