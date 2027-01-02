# 离线剧情译稿

仅处理项目 3489、0.98.5a-RC10/v3 的 `rules.json` 与 `rules/askoniaCrisis2.json`。在本目录用 Python 3.14 运行。准备和验收使用汉化仓库已配好依赖的解释器，验收还需其离线 Maven 缓存及 Java 环境。原版、汉化仓库及工作包只读。

## 准备与领批

准备时将 [v4 提示词](prompts/story-batch-v4.txt) 写入运行清单。场景名仅在顶部标注，供开发定位。只读依据和前情按需展示，本轮上游译文置于术语和剧本之前。下游公共正文排在分支之后，勿提前透露给玩家选项。待译清单收在文末。

同批 `rules.workpack.zip`、`rules.clustered.csv` 和 `rules.analysis.jsonl` 放在 `workpack/`，或指定 `--inputs`。默认从同级检出的 `Starsector-Localization-CN` 和 `starsector-rules-analyzer` 读取快照及可信 `review.py`，可用 `--repo`、`--review` 覆盖。只用本机可信的任务目录。

```powershell
$py = '..\..\Starsector-Localization-CN\.venv\Scripts\python.exe'
& $py -B -X utf8 builder.py prepare runs/pilot --game 'D:\Games\0985-RC10' --missions gaProbe rdsm --blind-missions gaProbe rdsm
& $py -B -X utf8 builder.py ready runs/pilot
```

`--glossary` 指定人工术语表。默认从 `--repo` 的六份快照生成虚拟实体表，也可用 `--entities <path>` 载入 `starsector-entities-v1` 文件。`prepare` 将实体表固定到运行目录的 `starsector-entities.json`，并在 `manifest.json` 记录其路径和摘要。验收读取固定副本，不重新读取实体快照。仅检索本单元待译槽位，命中时在人工术语下方附上限定用途的实体提示。高亮自动绑定只接受原片段或人工术语表中的唯一译法。

`--units` 可传一个或多个 `queue.csv` 的完整 `unit` 路径。省略两类筛选则全量排期，优先含状态 0 的任务线。`--hops 1` 只取直接来路，默认两跳；`--blind-missions` 屏蔽所列任务的快照译文。`coverage.json` 记录两表所有键，`manifest.json` 记录输入版本、完整默认单元、顺序、依赖和路径。准备不会触发翻译。

T3 调度器按 `ready` 返回的顺序分发，每个 ID 同时只派一次。不同任务线可并发。同线通过自检后再次运行 `ready`，自动装配上游新稿、开放下一单元。配置 `antigravity` / `gemini-4-neon`、`thought_level=high`。子代理只读指定 `task.md`，只写同目录的 `output.json`，随后执行自检。不要把清单、校验报告或其他单元交给模型。

```json
{"translations":[{"id":"原样槽位 ID","translation":"完整译文","note":""}]}
```

```powershell
& $py -B -X utf8 builder.py validate-unit runs/pilot <id>
```

自检落盘 `checkpoint.json`。失败时修正输出并重验；复跑 `prepare` 保留旧版本。输入或上游结果变更后，受影响的单元使用新版本目录。超出输出窗口时可分次交付槽位，每次保留完整上下文，合并成该单元的一个结果再自检。

后备 `api` 会产生外部调用。仅手动设置 `DRAFT_API_KEY` 后对已领批单元执行，接口为完整 HTTPS Chat Completions 地址。最小额度 32768，必须正常停止且正文非空。

```powershell
& $py -B -X utf8 builder.py api runs/pilot <id> --endpoint $endpoint --max-tokens 32768
```

## 按需润色

```powershell
& $py -B -X utf8 builder.py prepare-polish runs/pilot runs/polish
& $py -B -X utf8 builder.py ready runs/polish
& $py -B -X utf8 builder.py validate-unit runs/polish <id>
& $py -B -X utf8 builder.py verify runs/polish --release polish-01
```

指定独立空目录，默认润色初译清单中的全部单元；可用 `--units` 选取完整单元路径，所选初译须通过自检。按[润色提示词](prompts/story-polish-v3.txt)审校英文块下的初译与注记，提交每个槽位的完整终稿。`note` 留空或仅含空白时，验收自动沿用初译注记，不改写交稿文件；补充疑点时请保留原注记。

保留初译目录及其固定实体表。润色目录的 `verify` 回读初译检查点，核对来源并重建所选任务，随后执行与初译相同的完整门禁。仅打包本轮合格字段，不混入未选单元。初译变更后请用新目录重新准备。

## 验收与发布

```powershell
& $py -B -X utf8 builder.py verify runs/pilot --release pilot-01
& $py -B -X utf8 builder.py publish releases/starsector-story-draft.pilot-01.json --host $sshAlias --directory /srv/proxy-server/drafts --endpoint $proxyChatCompletions --dry-run
```

`verify` 重新核对基线，执行工作包检查、完整临时快照、Jar、全量渲染和物理 CSV 回读。仅打包合格整字段；不可定位的门禁错误阻断打包。查看 `validation_report.json` 中的 `pending`、`quarantine`、`summary` 和逐键覆盖，按 `retry` 指定的单元修正后重验。未确认的高亮和参与条件判断的赋值不猜填。新内容使用新发布标识。

发布前确认覆盖范围，成品会整包替换。`--dry-run` 不联网。实际发布须预先设置 `DRAFT_SMOKE_KEY` 并去掉该参数；远端目录需已存在、有写权限及 Python 3、`sha256sum`。脚本加锁，上传临时文件、核对摘要、归档旧包、原子替换，再校验 JSON 与 SSE 的命中头、批次和译稿。冒烟失败时检查远端 `archive/`，不会自动回滚。

测试：`uv run --no-project --with pytest --with fastapi python -B -X utf8 -m pytest tests -q`。测试只使用本地样例与模拟接口。
