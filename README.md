# pixel-gate

**确定性像素回归门禁框架** —— 用可重复的像素指标（SSIM / phash / 差异占比）对渲染帧做
自动化通过/失败判决，并自带 **正向 + 阴性自证**、**读数漂移审计** 与通用作业/显示守卫工具。

框架本身**不包含任何具体项目的标定数值或素材**：所有面板名、参考帧路径、区域框与阈值都
由配置给出；仓库内示例配置配在**程序生成的合成图**上，可完全离线复跑。

```
tools/cmp_visual.py        确定性像素对比引擎（SSIM / phash / diff_ratio / bbox）
tools/cmp_visual.sh        配置驱动的面板门禁运行器（渲染 → 对比 → RESULT 行）
tools/gate_selftest.py     系统级正向 + 阴性自证（正确帧必过，坏帧必红）
tools/gate_drift_audit.py  逐门读数漂移审计（整行 RESULT 基线，逐字符比对）
tools/cargo_q.sh           串行作业队列（FIFO + 锁 + 可选 build-slot）
tools/vdisplay.sh          虚拟显示生命周期 + 残留/孤儿守卫
tools/gpu_watchdog.py      GPU 显存看门狗 + 进程树守卫
fixtures/gen_synthetic.py  合成夹具生成器（确定性程序生成 PNG）
config/panels.example.json       示例面板配置（中性占位名）
config/thresholds.example.json   示例阈值（在合成夹具上标定）
config/baseline_readings.json    合成夹具上的基线读数（由 --write 生成）
tests/test_pixel_gate.py         端到端测试（纯标准库，可直接跑）
```

## 算法与判据口径

对比引擎 `cmp_visual.py` 只依赖 Pillow + Python 标准库（无需 numpy/scipy）。

- **灰度化**：`PIL convert("L")`（ITU-R 601-2 luma）。
- **工作分辨率**：默认 `1280x720`（`--size` 可改，需被 8 整除）；输入帧先灰度化再
  LANCZOS 缩放到工作分辨率，并记录源尺寸与缩放因子。
- **SSIM**：8x8 非重叠窗口，积分图求均值/方差/协方差；`C1=(0.01*255)^2`，
  `C2=(0.03*255)^2`（Wang 2004 常数）。方差 clamp 到 `>=0`、协方差投影到
  Cauchy–Schwarz 界，因此同图恒得精确 `1.0`。
- **phash**：32x32 DCT-II，取 8x8 低频，中位数阈值，64-bit；输出 Hamming 距离。
- **差异连通域**：逐像素绝对差 `>= diff_pixel_threshold` 二值化，按行 RLE + 并查集
  连通域，输出 bbox 的 x/y/w/h/area/mean_diff；`diff_ratio = 差异像素数 / 工作面积`。
- **亮像素口径**：luma >= 128（全局统一）。

**区域模式**

- `--region x,y,w,h`：只裁 `new`（设计空间整数像素）；`ref` 视为同区域裁片。两侧统一缩放
  到区域尺寸后走同一套指标；区域尺寸不被 8 整除时 SSIM 只覆盖左上对齐 floor 子矩形，并在
  `ssim.coverage` 记录实际覆盖（不补边、不合成像素）。
- `--regions name=...;... --ref-full-frame`：`ref` 是整帧，先缩放（LANCZOS）到设计分辨率，
  再按各 region 同坐标裁切。每个 region 独立判决；阈值文件的 `regions.<name>` 覆盖顶层门限，
  缺省回退顶层键。整帧趋势段 `full_frame_trend` 恒为 `informational`，**不参与 pass 判决**。

**判决**

- 配置了任一门限（`ssim_min` / `max_bboxes` / `max_phash_distance` / `max_diff_ratio`）
  则输出 `pass` / `fail`；`fail` 优先并给出 `fail_reasons`。
- 一个门限都没配则输出 `no_thresholds`：只出数，不判决。
- 退出码：`0` 通过；`1` 超阈值；`2` 用法/输入错误。

## 依赖

- Python 3.9+（用了 `from __future__ import annotations` 与内建泛型注解）；实测 3.14。
- **Pillow**（`pip install Pillow`）—— `cmp_visual.py`、`gate_selftest.py`、
  `gen_synthetic.py`。
- `numpy` **不需要**（引擎为纯算法实现）。
- `bash`、`flock`、`/proc`（Linux）—— 仅 shell 守卫工具用。
- 可选：`Xvfb`（`vdisplay.sh` 起虚拟显示）、`nvidia-smi`（`gpu_watchdog.py` 查显存）、
  `cargo`（`cargo_q.sh` 排队编译）。缺失时相应工具按 fail-closed 或明确报错处理。

## 快速开始

```bash
# 1) 生成合成夹具（确定性，可重复）
python3 fixtures/gen_synthetic.py --out fixtures/out

# 2) 用示例配置跑一个面板门禁（默认用合成图作为“渲染器”，完全离线）
bash tools/cmp_visual.sh main_menu
bash tools/cmp_visual.sh --list
bash tools/cmp_visual.sh --print-ref main_menu

# 3) 查看/刷新基线读数，并做漂移审计
python3 tools/gate_drift_audit.py --write
python3 tools/gate_drift_audit.py --check
```

## 如何自证（正向 + 阴性）

```bash
python3 tools/cmp_visual.py --selftest        # 引擎 10 项（含阴性对照）
python3 tools/gate_selftest.py                # 系统级：正向必过 + 5 类坏帧必红 + 余量 + 确定性
python3 tests/test_pixel_gate.py              # 端到端（纯标准库，等价 pytest 收集）
```

`gate_selftest.py` 每轮做：

- **正向**：每个面板的“正确合成帧”必须 `PASS`；
- **阴性**：对每个面板注入 `wrong_panel` / `blank` / `blur` / `shift` /
  `state_inversion` 五类坏帧，**每一类都必须 `FAIL`**（退出码 1）；
- **确定性**：同一面板连跑两次 `RESULT` 行逐字符一致；
- **余量**：正向指标必须在阈值内侧有正余量，且每个阴性样本至少越出一个阈值（否则报 `weak`）。

shell 工具同样自带自证：

```bash
bash tools/cargo_q.sh --self-test      # 互斥/FIFO/超时/可重入/崩锁回收 + 阴性控制
bash tools/vdisplay.sh --self-test     # /proc 引用判定（environ/cmdline/cwd/fd）+ 阴性控制
python3 tools/gpu_watchdog.py --self-test
```

## 配置项说明

### `config/panels.example.json`

```jsonc
{
  "design_size": [1280, 720],          // 设计空间（region 坐标与 --regions 基准）
  "fixtures_dir": "fixtures/out",      // 仅作说明/示例用
  "thresholds": "config/thresholds.example.json",  // 缺省阈值文件
  "panels": {
    "main_menu": {                      // 中性占位面板名，可任意改
      "ref": "fixtures/out/main_menu_ref_2560x1440.png", // 参考帧（绝对或仓内相对）
      "ref_full_frame": true,           // ref 为整帧 ⇒ 走 --regions 模式
      "regions": "main=0,88,1096,632;side=1096,0,184,720",
      "thresholds": "可选：该面板单独阈值文件"
    }
  }
}
```

- 面板名、`ref`、`regions` 全部是数据，`cmp_visual.sh` 不含任何硬编码面板名或阈值。
- 渲染“新帧”的方式：默认 `fixtures/gen_synthetic.py --emit-new <panel>`（离线合成）；
  要接真实渲染，设置 `PIXEL_GATE_RENDER_CMD`，它会被执行且环境里带 `PANEL` 与 `OUT`
  （例如 `PIXEL_GATE_RENDER_CMD='my-renderer --panel "$PANEL" --out "$OUT"'`）。

### `config/thresholds.example.json`

| 键 | 含义 |
|---|---|
| `ssim_min` | SSIM 下限（低于即 FAIL） |
| `max_diff_ratio` | 差异像素占比上限（`mask_px / 工作面积`） |
| `max_bboxes` | 差异连通域数量上限（计数非单调，慎用；可为 null） |
| `max_phash_distance` | phash Hamming 距离上限（0–64） |
| `diff_pixel_threshold` | 差异二值化的逐像素绝对差门限（默认 12） |
| `min_region_area` | 连通域最小面积（默认 16） |
| `regions.<name>.…` | 按 region 名覆盖上述门限（缺省回退顶层） |

任意门限为 `null` 即不启用该维度；四者全 `null` ⇒ `no_thresholds`（只出数）。

### 环境变量

| 变量 | 作用 |
|---|---|
| `PIXEL_GATE_CONFIG` | 面板配置路径（默认 `config/panels.example.json`） |
| `PIXEL_GATE_THRESHOLDS` | 阈值文件覆盖 |
| `PIXEL_GATE_WORKDIR` | 新帧落盘目录（默认 `runs/gate`） |
| `PIXEL_GATE_RENDER_CMD` | 生成新帧的命令（带 `PANEL`/`OUT`） |
| `PIXEL_GATE_Q_TIMEOUT` / `_NO_SLOT` / `_OWNER` / `_STATE` | `cargo_q.sh` 队列参数 |
| `PIXEL_GATE_DISPLAY` / `_RES` / `_XVFB` / `_STATE_DIR` / `_TARGET_MARKER` / `_TMP_GLOBS` | `vdisplay.sh` 参数 |
| `GPU_VRAM_THRESHOLD_PCT` / `GPU_VRAM_SMI_TIMEOUT_S` | `gpu_watchdog.py` 阈值与超时 |

## 读数漂移审计

`gate_drift_audit.py` 把每个面板完整的 `RESULT` 行存为基线（`config/baseline_readings.json`），
`--check` 逐门重跑并**逐字符**比对：

- `--write` 拒写不以 `RESULT` 开头的读数（空读数/崩溃输出永不入基线，fail-closed）；
- `--check` 只比对 `readings`，`note` 变化不算漂移；`--write` 保留手工追加的 note；
- 退出码：0 零漂移；1 有漂移（打印 unified diff）；2 输入/环境错误。

## 限制

- 指标是**像素级回归**，不验证语义；参考帧需由使用者自行准备并保证稳定。
- SSIM/差异阈值与参考帧的分辨率、缩放路径相关：换参考帧或改工作分辨率须重新标定。
- `--regions` 模式假定 `new` 恰为设计分辨率、`ref` 为整帧；其他尺寸会明确报错而非猜。
- 浮点读数可能随 Pillow 版本升级在末位漂移；接口与基线因此提供 `--write` 重采集与
  整行比对，便于一眼看出「环境变了」而非源码回退。
- `cargo_q.sh` 的数组槽位（build-slot）为可选外部工具；缺失时退化为保守串行编译。
- `vdisplay.sh` 的孤儿清理只读 `/proc` 并对当前用户的匹配进程动作，且仅在 `--kill-orphans`
  下才发信号；`--residue` 为只读。
- `gpu_watchdog.py` 依赖 `nvidia-smi` 时不可判定一律 fail-closed（不当作 ok）。

## 许可

MIT，见 `LICENSE`。
