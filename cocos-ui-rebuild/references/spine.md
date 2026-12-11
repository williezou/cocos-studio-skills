# 根据 Spine 内容更新 CSD 与图集

当界面已有静态 CSD（或准备同步接入整页 Spine / 入场动效）且美术交付了新的页面 Spine 资源（`.json` + `.atlas` + `.png`）时，使用 `scripts/inspect_spine.py`（纯 Python 3 标准库，无需 Pillow）先做结构、时序与资源比对，再最小化修改 CSD、CSI 与业务接入代码。

## 1. 用脚本一次摸清 Spine 内容

```bash
python3 "$SKILL/scripts/inspect_spine.py" summary /path/to/page.json --text
python3 "$SKILL/scripts/inspect_spine.py" timeline /path/to/page.json --text
python3 "$SKILL/scripts/inspect_spine.py" diff-csd /path/to/page.json \
  --csd /studio/ui/Page.csd \
  --csi /studio/ui/images.csi --text
```

去掉 `--text` 可输出完整 JSON 供二次处理。三个子命令分别解决：

1. **`summary`**：
   - 输出骨骼/插槽/皮肤/动画数量与时长。
   - **区分有图插槽（`Visual slots`）与空/参考插槽（`Reference/empty slots`）**：只有真正挂载了 `region`/`mesh` 附件的插槽才会在运行时画出画面；空插槽通常是美术制作动效时的参考占位，对应 UI 仍须保留在 CSD 中。
   - **多语言皮肤检查**：兼容 Spine 3.7（`skins` 为 dict）与 3.8+（`skins` 为 list），列出 `cn`/`en`/`tw` 等语言皮肤各自覆写的插槽。
   - **Atlas 完整性校验**：检查 `.atlas` 引用的 PNG 是否存在、声明 `size:` 与实际 PNG IHDR 尺寸是否一致，以及 JSON 引用的所有视觉附件是否都在 `.atlas` 中存在。查找 region 名时**优先取附件 `path` 字段，缺省才取附件 key**，避免多语言复用同一张图时误报缺图。

2. **`timeline`**：
   - 输出所有动画时长，并针对 `in`（或 `--anim <name>`）按时间列出全部 **Event** 与插槽 `color`/`attachment` 轨迹。
   - 按插槽淡入起点（`fade_in_start`，即 `alpha: 0 -> >0` 过渡前的最后零透明度帧时间）与事件时间点对齐（默认窗口 `0.08s`，可用 `--window` 调整），快速确定每个事件（如 `dj_in`、`list_in`、`text_in`、`btn1_in`）对应哪组业务节点。

3. **`diff-csd`**：
   - 扫描 CSD 行尾（`CRLF`/`LF`）、现有 Spine 挂点（名称含 `spine` 的节点）以及所有图片引用节点。
   - 交叉比对 Spine 附件 stem 与 CSD/CSI 图片 stem，标出疑似已被 Spine 接管的重复节点与 CSI 冗余帧。
   - 列出 CSI 中当前不被传入 CSD 引用的帧（注意：部分帧可能由 JS 代码动态 `loadTexture`/`setSpriteFrame` 使用，如奖励图标、状态角标、关闭/信息通用图标，清理 CSI 前必须先在业务代码中检索确认）。

## 2. 更新 CSD 与 CSI 的标准步骤

1. **确定 Spine 接管范围**：结合 `summary` 的 `Visual slots` 与设计稿/运行截图，逐项确认哪些静态背景、标题艺术字、装饰底板已由 Spine 绘制；其余交互按钮、文字、列表、动态图标和参考占位对应的节点保留在 CSD。
2. **调整 CSD 节点树**：
   - 在合适 Z-order 放入 Spine 挂点（如居中容器下的 `m_spineRoot` / `m_spineNode`，通常位于半透遮罩之上、业务交互控件之下）。
   - 删除已被 Spine 接管的重复静态节点，保留动态控件与原有成员绑定名（`m_*`）。
   - 修改已有 CSD 时保持原有行尾格式（CRLF/LF），改完用 `git diff --numstat` 确认未误改整文件。
3. **瘦身 CSI 与散图**：
   - 从 `.csi` 中移除确定不再被 CSD 或 JS 代码引用的图片（可结合 `diff-csd` 的 `unused_by_given_csds` + `rg` 检索 JS 引用）。
   - 若剩余图片总面积显著减小，同步调小 `.csi` 的 `MaxSize`（如 `2048` → `1024` 或 `256`）。
   - 同步清理不再被引用的孤立散图（如已被整页 Spine 替代的大尺寸底图）。
4. **校验、重打图集与导出 CSB**：
   - 用 `cocos_ui.py check` 检查修改后的 CSD。
   - 用 `pack_atlas.py` 按更新后的 CSI 重打图集（自动逐像素回读校验）；若涉及共享素材软链，确保 `--resource-root` 能解析全部路径。
   - 用 `csd2csb --check <input.csd> <output.csb>` 导出 `.csb`。

## 3. 业务代码接入 Spine 的核对清单

- **入场事件同步**：
  - 按 `timeline` 输出的事件清单将业务节点分组；加载 Spine 后先隐藏待入场组，在 `onEvent` 回调中按 `event.stringValue` 逐组显示。
  - 在 `in` 动画的 `onComplete` 中兜底全显所有节点组，防止掉帧、跳过动画或切后台漏触发事件导致节点永久不可见。
  - 页面退出（`goingLeave` 等）时移除/清理 Spine 实例。
  - 静态兜底策略按项目约定与用户需求决定；若不需要静态图兜底，Spine 加载失败时仍需立即全显所有业务节点，避免界面卡死在全隐藏态。
- **多语言皮肤**：若 `summary` 显示存在 `cn`/`en`/`tw` 等多语言皮肤，加载时开启对应语言皮肤切换。
- **子 Spine 预览挂点（如道具/鱼竿/角色展示）**：
  - 用 `summary` 查看子 Spine 主体附件的原始像素尺寸（不要只看 `skeleton.width/height`，有时包含透明特效包围盒）。
  - 注意项目中预览封装函数是否基于容器宽高计算 `fit` 系数（例如 `fit = min(1, w/600, h/750)`）并乘到 `offsetX`/`offsetY` 上：容器传得过小会意外把偏移量压扁。
  - 缩放与位置微调必须对照真机/H5 实际截图确认后再单点修改。
