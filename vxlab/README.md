# 离线 VXLAN / EVPN 虚拟机迁移排障台（vxlab）

一个纯离线的 Flask 单页应用，用于排障 **虚拟机热迁移后，部分宿主机（VTEP）
仍把单播报文发往旧位置** 的问题。内置一套完整迁移样例，逐步重放数据面实际接入
变化与控制面 EVPN MAC 通告/撤回，并让两台样例发端在同一步各自试发单播做对照。

## 建模规则

- 每台 VTEP 维护本地 EVPN RIB，键为 **(VNI, MAC)**；两个 VNI 可以有相同 MAC，互不干扰。
- 每个键只保留本机收到且仍有效的**最优通告**：移动序号（seq）高者优先，同序号按来源 VTEP 标识小者优先。
- **撤回只移除对应来源（originator）的通告**，其他来源的通告原样保留；所有来源都消失后该键才删除。
- 低序号通告不会覆盖已有的高序号通告（记录为 `ignored_lower_seq`）。
- 通告可只送达部分 VTEP（模拟路由反射传播差），各 VTEP RIB 因此可以分叉。
- 单播试发严格只用**本机 RIB**：
  - RIB 查空 → 入端无法选择封装目的 VTEP，首个丢包环节 `ingress_lookup_miss`；
  - RIB 指向某 VTEP，但目的 VM 并未实际接入该端同一 VNI → 解封装后出端查空，首个丢包环节 `egress_vni_miss`；
  - RIB 指向与实际接入一致 → 投递成功。

## 内置样例（7 步）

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

## 启动方式

### Docker Compose（推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

容器以只读根文件系统运行，仅暴露 8000 端口，自带基于标准库的 healthcheck。

### 本地直接运行（无 Docker 时）

```bash
./run_local.sh        # 自动建 .pylibs 并安装 Flask，然后启动
# 或手动：
python3 -m pip install --target .pylibs -r requirements.txt
PYTHONPATH=.pylibs:app python3 app/app.py
```

## 页面与 API

- 顶部可首/末步、上一步/下一步、下拉跳转，也支持键盘 ←/→ 前后翻看任一步。
- 单页展示：步骤叙述、实际接入表与变化流水、四台 VTEP 的有效 RIB、本步各 VTEP 收到的通告/撤回及处理效果。
- 试发表单填 VNI + 目的 MAC（支持 `aa:bb:..`、`aabb.ccdd.eeff`、`aa-bb-..` 写法，自动归一化），
  两路结果都显示选中的目的 VTEP，并核对该端同一 VNI 的实际接入，给出投递结果或首个丢包环节。

API：

- `GET /api/scenario`：场景元数据
- `GET /api/steps/<index>`：该步完整状态（接入、RIB、事件）
- `GET /api/probe?step=<i>&vni=<vni>&mac=<mac>`：双发端同一步试发对照

## 自测

```bash
python3 -I tests/test_vxlab.py          # 仅引擎（标准库即可）
# 安装 Flask 后同一条命令会自动追加 5 项 Web API 测试，共 14 项
```

## 目录结构

```
vxlab/
├── app/
│   ├── app.py            # Flask 路由与 API
│   ├── engine.py         # 重放引擎：RIB 推导 + 单播试发（纯标准库）
│   ├── scenario.py       # 内置迁移样例
│   ├── templates/index.html
│   └── static/{app.js,style.css}
├── tests/test_vxlab.py
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
└── run_local.sh
```

## 余项与边界

- 样例数据为静态内置，不接真实 EVPN 设备；后续可在 `scenario.py` 的事件结构上
  增加 JSON 导入以对接真实抓包/路由采集结果。
- 未模拟 BUM 泛洪、ARP 代理解析过程与 VTEP 间 Underlay 可达性；单播路径只聚焦
  “入端 RIB 选择目的 VTEP → 出端 VNI 接入核对”这一与题目相关的环节。
- 同序号冲突按来源 VTEP 标识字典序确定性打破，仅为离线演示的确定性规则。
