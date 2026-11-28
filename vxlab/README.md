# 离线 VXLAN / EVPN 虚拟机迁移排障台（vxlab）

一个纯离线的 Flask 单页应用，用于排障 **虚拟机热迁移后，部分宿主机（VTEP）
仍把单播报文发往旧位置** 的问题。逐步重放数据面实际接入变化与控制面 EVPN MAC
通告/撤回，并让两台样例发端在同一步各自试发单播做对照。内置 7 步教学样例，
并附一份 **10,000 步** 的批量迁移记录；长记录回放采用有界内存实现。

## 建模规则

- 每台 VTEP 维护本地 EVPN RIB，键为 **(VNI, MAC)**；两个 VNI 可以有相同 MAC，互不干扰。
- 每个键只保留本机收到且仍有效的**最优通告**：移动序号（seq）高者优先，同序号按来源 VTEP 标识小者优先。
- **撤回只移除对应来源（originator）的通告**，其他来源的通告原样保留；所有来源都消失后该键才删除。
- **优选通告被撤回后，立即改用仍有效的备选通告**（次高 seq，再按来源标识），而不是退化成查空。
- 低序号通告不会覆盖已有的高序号通告（记录为 `ignored_lower_seq`）。
- 通告可只送达部分 VTEP（模拟路由反射传播差），各 VTEP RIB 因此可以分叉。
- 单播试发严格只用**所查步骤**的本机 RIB 与**该步**的实际接入表：
  - RIB 查空 → 入端无法选择封装目的 VTEP，首个丢包环节 `ingress_lookup_miss`；
  - RIB 指向某 VTEP，但目的 VM 在该步并未实际接入该端同一 VNI → 解封装后出端查空，
    首个丢包环节 `egress_vni_miss`；
  - RIB 指向与该步实际接入一致 → 投递成功。

## 长记录的内存模型

`ReplayStore`（`app/engine.py`）不再为每一步物化完整状态，而是：

- 全量回放一次记录，按 `ceil(步数 / 62)` 的间隔做**检查点**。检查点保存的是
  接入表 + **按来源（origin）分开的 RIB**（撤回后回退备选通告必须靠它），
  而不是只保存收敛后的最优路由。
- 常驻的完整「接入表 + RIB」状态 **最多 64 份**：62 份持久检查点 + 1 份查询工作区
  + 1 份返回给请求的收敛 RIB。
- 累计「接入流水」在全库**只存一份**（`_attachment_log`），单步查询只按该步的
  切点返回一个只读前缀视图 `LogView`，不复制。
- 每次步骤查询 / 试发查询都从**不晚于目标步的最近检查点**继续重放，
  最多重放 **200 步**（10,000 步记录的实际间隔为 162 步，实测单次最多 161 步）。
- 任意顺序（前跳、回跳、乱序）查询结果都与从头逐步回放一致；测试对 10,000 步
  做了全量乱序比对。

容量边界：在 62 个检查点、200 步上限下，**≤ 12,400 步**的记录都能同时满足
两个上限；更长的记录会在启动时于 stderr 打出告警（此时常驻状态仍 ≤ 64，
但单次重放会超过 200 步）。

## 样例

### 内置 7 步样例

四台 VTEP：leaf1–leaf4；两台对照发端为 leaf2（发端 A）、leaf3（发端 B）。

| 步 | 数据面 | 控制面关键事件 | 双发端试发结果 |
|---|---|---|---|
| 0 | vm-red 接入 leaf1/VNI100；同 MAC 的 vm-blue 在 leaf1/VNI200 | leaf1 seq100 全网通告 | 均 → leaf1，成功 |
| 1 | vm-red 切到 leaf4（数据面先动） | 无 | 均仍 → leaf1，出端丢包 |
| 2 | 仍在 leaf4 | leaf4 seq200 只到 leaf2/leaf4 | leaf2 → leaf4 成功；leaf3 → leaf1 丢包 |
| 3 | 仍在 leaf4 | leaf1 撤回 seq100（同源撤回） | leaf2 成功；leaf3 RIB 查空，入端丢包 |
| 4 | 仍在 leaf4 | leaf4 seq200 补送 leaf3 | 均 → leaf4，成功 |
| 5 | leaf4 断开、leaf3 尚未接入（控制面抢先） | leaf3 seq300 全网通告 + leaf4 撤回 | 均 → leaf3，出端丢包 |
| 6 | vm-red 接入 leaf3/VNI100 | 无 | 均 → leaf3，成功，收敛 |

VNI200 中相同 MAC 的虚拟机全程留在 leaf1，任何步骤都正常投递，用于验证 VNI 是 RIB 键的一部分。

### 附带的 10,000 步样例

`samples/scenario_10000.json`（约 3 MB）与内置样例结构完全相同，由
`tools/generate_sample.py` 生成：40 台虚拟机轮流经历「数据面迁移 → 新通告部分送达
→ 旧来源撤回（此时部分 VTEP 必须回退到备选来源）→ 通告补齐全网」四阶段，
共 10,000 步、5,000 余条控制面事件。可重新生成：

```bash
python3 tools/generate_sample.py samples/scenario_10000.json
```

## 启动方式

### Docker Compose（推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器默认加载附带的 10,000 步样例，可在 `docker-compose.yml` 中通过
`VXLAB_SCENARIO` 指向挂载进容器的其他同结构 JSON。容器以只读根文件系统运行，
仅暴露 8000 端口，healthcheck 走标准库访问 `/api/runtime`（O(1)，不触发整段重放）。

### 加载本地 JSON 记录

启动时按以下优先级选择记录，未指定则用内置 7 步样例：

1. 命令行第一个参数：`python3 app/app.py /path/to/scenario.json`
2. 环境变量：`VXLAB_SCENARIO=/path/to/scenario.json`
3. 内置样例

JSON 必须与内置样例同结构（`id` / `title` / `vteps` / `senders` / `vms` /
`steps[].{title,narrative,events}`），加载时校验 VTEP、发端与事件类型。

### 本地直接运行（无 Docker 时）

```bash
./run_local.sh        # 自动建 .pylibs 并安装 Flask，然后启动
# 或手动：
python3 -m pip install --target .pylibs -r requirements.txt
PYTHONPATH=.pylibs:app VXLAB_SCENARIO=samples/scenario_10000.json python3 app/app.py
```

## 页面与 API

- 顶部可首/末步、上一步/下一步、下拉跳转（超长记录自动改为「步号跳转」输入框），
  也支持键盘 ←/→ 前后翻看任一步。
- 单页展示：步骤叙述、实际接入表与接入流水（长记录只预览最近 40 条，可展开全部前缀）、
  四台 VTEP 的有效 RIB、本步各 VTEP 收到的通告/撤回及处理效果。
- 页脚显示运行期诊断：总步数、常驻状态数 / 上限、单次最多重放步数（实测）、
  接入流水条数与份数、数据源。
- 试发表单填 VNI + 目的 MAC（支持 `aa:bb:..`、`aabb.ccdd.eeff`、`aa-bb-..` 写法，自动归一化），
  两路结果都显示选中的目的 VTEP，并核对该端同一 VNI 在该步的实际接入，给出投递结果或首个丢包环节。

API（响应格式与原版一致）：

- `GET /api/scenario`：场景元数据与全部步骤标题/叙述
- `GET /api/steps/<index>`：该步完整状态（接入、RIB、事件、累计接入流水前缀）
- `GET /api/probe?step=<i>&vni=<vni>&mac=<mac>`：双发端同一步试发对照
- `GET /api/runtime`（**新增诊断接口**）：常驻状态数、检查点间隔、单次重放步数等计数

## 自测

```bash
python3 -I tests/test_vxlab.py          # 仅引擎（标准库即可）
# 安装 Flask 后同一条命令会自动追加 Web API 测试
PYTHONPATH=.pylibs python3 tests/test_vxlab.py   # 共 27 项，含 10k 步长记录测试
```

长记录测试覆盖：常驻状态 ≤ 64、接入流水只存一份、单次重放 ≤ 200 步、
乱序/回跳查询与全量重放逐字段一致、撤回后回退备选通告且按所查步骤的实际接入判定投递。

## 目录结构

```
vxlab/
├── app/
│   ├── app.py            # Flask 路由与 API
│   ├── engine.py         # 有界内存重放引擎 + 单播试发（纯标准库）
│   ├── scenario.py       # 内置样例 + 本地 JSON 加载/校验
│   ├── templates/index.html
│   └── static/{app.js,style.css}
├── samples/scenario_10000.json   # 万步同结构样例
├── tools/generate_sample.py      # 万步样例生成器
├── tests/test_vxlab.py
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── run_local.sh
```

## 余项与边界

- 样例数据为静态离线记录，不接真实 EVPN 设备；JSON 导入可对接真实抓包/路由采集结果。
- 未模拟 BUM 泛洪、ARP 代理解析过程与 VTEP 间 Underlay 可达性；单播路径只聚焦
  “入端 RIB 选择目的 VTEP → 出端 VNI 接入核对”这一与题目相关的环节。
- 同序号冲突按来源 VTEP 标识字典序确定性打破，仅为离线演示的确定性规则。
- 超过 12,400 步的记录无法同时满足「常驻 ≤ 64 步状态」和「单次重放 ≤ 200 步」，
  当前以启动告警提示（如需支持更长记录，可改为序列化检查点到磁盘并复用工作区）。
