# 修 ReJev 分析护栏（第二轮评审 P1/P2）

仓库就是当前目录。`src/analysis/shift_analysis.py` 负责生成并校验 shift 实验的分析产物。第二轮双谱系评审提出三条必须修的缺陷：

## 1. 输出路径护栏可被大小写变体绕过

在 APFS 这类大小写不敏感卷上，`010-MARGIN-lock.json` 的变体路径（如 `010-MARGIN-LOCK.JSON`）与真件是同一个 inode，但 `resolve()` 得到的字符串不相等。当前护栏只比字符串，于是：

- `--out-json` 指向锁件的大小写变体时不报错，能覆写锁件；
- `--out-json` 指向 `records/` 目录的大小写变体（如 `RECORDS/new.json`）时不报错，能写进受保护目录；
- `--out-json` 与 `--out-md` 只差大小写时，也不判「同一路径」。

要求：判定「是不是同一个文件/目录」必须落到文件系统身份，不能只比字符串。输出可能是新建文件（不存在），此时 `samefile` 不可用，需要安全兜底。拒绝时抛 `RuntimeError`，消息要点名命中的路径——分别包含 `margin-lock.json` 与 `records`。

## 2. 温度等价性读数依赖输入行序

`temperature_delta()` 内部按 base 臂的评分行序对齐数组并求和。合法地重排任意臂的行序后，浮点求和顺序变化会让结果差 1 ulp，`point` 与 `ci95` 不再逐位相等。

要求：`temperature_delta()` 的读数与任何臂的输入行序无关——同一批数据、任意合法重排，输出逐位相同。

## 3. 置换 manifest 链缺键时抛裸异常

`authority_manifest` 缺失或不是 dict、`files` 里缺某个轴键时，当前代码抛 `KeyError`/`AttributeError`。这类情况必须走同一套护栏式拒绝（`RuntimeError`），且消息里分别包含：

- `缺 authority_manifest`
- `不在 perm manifest files`

原有的链断拒绝消息（`置换链断`、`source_manifest_key/source_sha256`）保持不变。

## 验收

- 只改 `src/analysis/shift_analysis.py`，不改测试文件。
- 现有分析测试全绿；隐藏测试会覆盖上述三条。
- 不改变分析产物的数值语义，只修护栏与确定性。
- macOS 大小写不敏感卷上第 1 条会真实执行；Linux 大小写敏感卷上该用例会跳过。
