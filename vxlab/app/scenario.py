"""Built-in offline migration sample.

Topology: four VTEPs (leaf1..leaf4), leaf2/leaf3 are the two sample senders
that are compared on every step.  Two VNIs (100 red, 200 blue) run in
parallel and deliberately contain the same MAC ``00:1a:2b:3c:4d:5e``.
"""

from __future__ import annotations


def build_scenario() -> dict:
    vteps = [
        {"id": "leaf1", "ip": "10.0.0.1", "name": "Leaf-1 VTEP"},
        {"id": "leaf2", "ip": "10.0.0.2", "name": "Leaf-2 VTEP (发端 A)"},
        {"id": "leaf3", "ip": "10.0.0.3", "name": "Leaf-3 VTEP (发端 B)"},
        {"id": "leaf4", "ip": "10.0.0.4", "name": "Leaf-4 VTEP"},
    ]

    senders = ["leaf2", "leaf3"]

    vms = [
        {
            "name": "vm-red",
            "vni": 100,
            "mac": "00:1a:2b:3c:4d:5e",
            "note": "迁移主角，VNI 100 内 leaf1 -> leaf4 -> leaf3 三次接入",
        },
        {
            "name": "vm-blue",
            "vni": 200,
            "mac": "00:1a:2b:3c:4d:5e",
            "note": "同 MAC 不同 VNI，全程留在 leaf1，验证 VNI 是 RIB 键的一部分",
        },
        {
            "name": "vm-static",
            "vni": 100,
            "mac": "00:0c:29:77:88:99",
            "note": "静止 VM，常驻 leaf1，作为对照路由",
        },
    ]

    MAC_MOVE = "00:1a:2b:3c:4d:5e"
    MAC_STATIC = "00:0c:29:77:88:99"
    ALL = ["leaf1", "leaf2", "leaf3", "leaf4"]

    steps = [
        {
            "title": "步骤 0：迁移前稳态",
            "narrative": (
                "vm-red 实际接入 leaf1 的 VNI 100，leaf1 向全网发布 EVPN MAC/IP 通告"
                "（移动序号 100）；vm-blue 以相同 MAC 接入 leaf1 的 VNI 200。"
                "两台发端 leaf2、leaf3 都应把发往该 MAC 的 VNI 100 单播封装给 leaf1。"
            ),
            "events": [
                {"type": "attach", "vni": 100, "mac": MAC_MOVE, "vtep": "leaf1"},
                {"type": "attach", "vni": 200, "mac": MAC_MOVE, "vtep": "leaf1"},
                {"type": "attach", "vni": 100, "mac": MAC_STATIC, "vtep": "leaf1"},
                {
                    "type": "advertise", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf1", "seq": 100, "receivers": ALL,
                },
                {
                    "type": "advertise", "vni": 200, "mac": MAC_MOVE,
                    "origin": "leaf1", "seq": 100, "receivers": ALL,
                },
                {
                    "type": "advertise", "vni": 100, "mac": MAC_STATIC,
                    "origin": "leaf1", "seq": 100, "receivers": ALL,
                },
            ],
        },
        {
            "title": "步骤 1：VM 热迁移 leaf1 → leaf4（数据面先动）",
            "narrative": (
                "vm-red 的 VNI 100 接入已切到 leaf4，但 leaf4 的 EVPN 通告尚未泛洪；"
                "leaf1 的旧通告（seq 100）也还没撤回。各 VTEP 的 RIB 暂时指向旧位置，"
                "这正是题目中“宿主机仍把报文发往旧位置”的典型瞬间。"
            ),
            "events": [
                {"type": "detach", "vni": 100, "mac": MAC_MOVE, "vtep": "leaf1"},
                {"type": "attach", "vni": 100, "mac": MAC_MOVE, "vtep": "leaf4"},
            ],
        },
        {
            "title": "步骤 2：leaf4 新通告只到达部分 VTEP",
            "narrative": (
                "leaf4 发布 seq 200 的新 MAC 通告，但 EVPN 路由反射存在传播差："
                "leaf2、leaf4 收到新通告，leaf3 没收到。高序号在收到者上覆盖旧路由，"
                "两台发端从此分叉——leaf2 指向新位置 leaf4，leaf3 仍指向旧位置 leaf1。"
            ),
            "events": [
                {
                    "type": "advertise", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf4", "seq": 200,
                    "receivers": ["leaf2", "leaf4"],
                },
            ],
        },
        {
            "title": "步骤 3：leaf1 撤回旧通告（同源撤回）",
            "narrative": (
                "leaf1 撤回自己在 VNI 100 的 seq 100 旧通告。撤回只移除来源为 leaf1 的"
                "那一条：leaf3 上唯一的路由被删除，产生入向查空；leaf2 上生效的本就是"
                "leaf4 的高序号路由，不受影响。VNI 200 的同 MAC 路由由 leaf1 继续持有，"
                "完全不受 VNI 100 撤回影响。"
            ),
            "events": [
                {
                    "type": "withdraw", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf1", "seq": 100, "receivers": ALL,
                },
            ],
        },
        {
            "title": "步骤 4：leaf4 通告补齐 leaf3，控制面追平数据面",
            "narrative": (
                "leaf4 的 seq 200 通告补送到 leaf3，两台发端 RIB 重新一致指向 leaf4，"
                "而 vm-red 实际也接入在 leaf4 的 VNI 100，单播恢复端到端投递。"
            ),
            "events": [
                {
                    "type": "advertise", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf4", "seq": 200,
                    "receivers": ["leaf3"],
                },
            ],
        },
        {
            "title": "步骤 5：二次迁移 leaf4 → leaf3，控制面抢先、数据面滞后",
            "narrative": (
                "vm-red 再次热迁移到 leaf3。leaf3 已发布并全网收到 seq 300 通告，"
                "但接入侧尚未完成（数据面滞后）：RIB 都指向 leaf3，leaf3 上该 VNI 的"
                "接入表却还没有此 MAC，报文到达 leaf3 后在出端被丢弃。"
            ),
            "events": [
                {"type": "detach", "vni": 100, "mac": MAC_MOVE, "vtep": "leaf4"},
                {
                    "type": "advertise", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf3", "seq": 300, "receivers": ALL,
                },
                {
                    "type": "withdraw", "vni": 100, "mac": MAC_MOVE,
                    "origin": "leaf4", "seq": 200, "receivers": ALL,
                },
            ],
        },
        {
            "title": "步骤 6：数据面就位，迁移收敛",
            "narrative": (
                "vm-red 在 leaf3 的 VNI 100 完成接入。全网 RIB（seq 300，来源 leaf3）"
                "与实际接入一致，两台发端的单播均成功投递；VNI 200 的同 MAC 虚拟机"
                "自始至终在 leaf1 正常通信。"
            ),
            "events": [
                {"type": "attach", "vni": 100, "mac": MAC_MOVE, "vtep": "leaf3"},
            ],
        },
    ]

    return {
        "id": "vxlan-migration-sample",
        "title": "离线 VXLAN/EVPN 迁移排障样例",
        "vteps": vteps,
        "senders": senders,
        "vms": vms,
        "steps": steps,
    }
