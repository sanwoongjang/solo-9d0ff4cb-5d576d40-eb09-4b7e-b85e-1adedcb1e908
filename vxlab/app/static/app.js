/* Offline VXLAN/EVPN troubleshooting SPA — vanilla JS, no dependencies. */
(function () {
  "use strict";

  const META = window.STEPS_META;
  const SCENARIO = window.SCENARIO;
  // For long records the server omits the per-step titles; use the count so
  // navigation stays correct without shipping 10k titles into the page.
  const STEP_COUNT = SCENARIO.step_count || META.length;
  const VTEP_MAP = Object.fromEntries(SCENARIO.vteps.map((v) => [v.id, v]));
  let current = 0;
  const DEFAULT_VM = (SCENARIO.vms && SCENARIO.vms[0]) || {
    vni: "100",
    mac: "00:1a:2b:3c:4d:5e",
  };
  let lastForm = { vni: String(DEFAULT_VM.vni), mac: DEFAULT_VM.mac };

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    }[c]));

  // --------------------------------------------------------------------------
  // navigation
  // --------------------------------------------------------------------------

  const select = $("step-select");
  // Only populate the dropdown with a bounded number of options; a 10,000
  // step record would otherwise build 10,000 DOM nodes up front.
  const MAX_SELECT_OPTIONS = 500;
  if (META.length <= MAX_SELECT_OPTIONS) {
    META.forEach((s) => {
      const opt = document.createElement("option");
      opt.value = s.index;
      opt.textContent = `${s.index} · ${s.title}`;
      select.appendChild(opt);
    });
  } else {
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = `共 ${STEP_COUNT} 步，请用跳转/上下步`;
    select.appendChild(placeholder);
    select.disabled = true;
  }

  function gotoStep(idx) {
    idx = Math.max(0, Math.min(STEP_COUNT - 1, idx));
    current = idx;
    Promise.all([
      fetch(`/api/steps/${idx}`).then((r) => r.json()),
      fetch(
        `/api/probe?step=${idx}&vni=${encodeURIComponent(lastForm.vni)}` +
        `&mac=${encodeURIComponent(lastForm.mac)}`
      ).then((r) => r.json()),
    ])
      .then(([step, probeData]) => {
        renderStep(step);
        if (probeData.error) {
          renderProbeError(probeData.error);
        } else {
          renderProbe(probeData);
        }
      })
      .catch((e) => renderProbeError(String(e)));
  }

  $("btn-first").addEventListener("click", () => gotoStep(0));
  $("btn-prev").addEventListener("click", () => gotoStep(current - 1));
  $("btn-next").addEventListener("click", () => gotoStep(current + 1));
  $("btn-last").addEventListener("click", () => gotoStep(STEP_COUNT - 1));
  select.addEventListener("change", (e) => gotoStep(Number(e.target.value)));
  $("btn-jump").addEventListener("click", () => {
    const raw = $("step-jump").value.trim();
    if (raw === "") return;
    const n = Number(raw);
    if (!Number.isFinite(n)) return;
    gotoStep(Math.trunc(n));
  });
  $("step-jump").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("btn-jump").click();
    }
  });
  document.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
    if (e.key === "ArrowLeft") gotoStep(current - 1);
    if (e.key === "ArrowRight") gotoStep(current + 1);
  });

  // --------------------------------------------------------------------------
  // step rendering
  // --------------------------------------------------------------------------

  function renderStep(step) {
    select.value = step.index;
    $("step-label").textContent = `步骤 ${step.index} / ${STEP_COUNT - 1}`;
    $("step-jump").value = step.index;
    $("step-title").textContent = step.title;
    $("step-narrative").textContent = step.narrative;

    // actual attachment
    const body = $("attach-body");
    body.innerHTML = "";
    if (step.attachment.length === 0) {
      body.innerHTML = `<tr><td colspan="3" class="empty">（无接入记录）</td></tr>`;
    }
    step.attachment.forEach((a) => {
      const tr = document.createElement("tr");
      tr.innerHTML =
        `<td>${a.vni}</td><td><code>${esc(a.mac)}</code></td>` +
        `<td><strong>${esc(a.vtep)}</strong> <span class="dim">${esc(VTEP_MAP[a.vtep]?.ip || "")}</span></td>`;
      body.appendChild(tr);
    });

    // The cumulative log can be long on a 10k-step record. Render the tail
    // that matters for this step (most recent entries first) and let the
    // operator expand the whole prefix on demand.
    const LOG_PREVIEW = 40;
    const log = step.attachment_log || [];
    const logBox = $("attach-log");
    const entries = log.slice(-LOG_PREVIEW);
    logBox.innerHTML =
      (log.length > LOG_PREVIEW
        ? `<div class="log-more">本步累计接入流水 ${log.length} 条，仅显示最近 ${LOG_PREVIEW} 条 ` +
          `<button type="button" id="btn-full-log">显示全部</button></div>`
        : "") +
      entries
        .slice()
        .reverse()
        .map(
          (l) => `<div class="tl-item ${l.action}">
            <span class="tl-step">步${l.step}</span>
            <span class="badge ${l.action}">${l.action === "attached" ? "接入" : "断开"}</span>
            VNI ${l.vni} · <code>${esc(l.mac)}</code>
            ${l.before ? `离开 ${esc(l.before)}` : ""}
            ${l.after ? `→ 接入 ${esc(l.after)}` : "→ （未接入）"}
          </div>`
        )
        .join("");
    const fullBtn = $("btn-full-log");
    if (fullBtn) {
      fullBtn.addEventListener("click", () => {
        logBox.innerHTML = log
          .map(
            (l) => `<div class="tl-item ${l.action}">
              <span class="tl-step">步${l.step}</span>
              <span class="badge ${l.action}">${l.action === "attached" ? "接入" : "断开"}</span>
              VNI ${l.vni} · <code>${esc(l.mac)}</code>
              ${l.before ? `离开 ${esc(l.before)}` : ""}
              ${l.after ? `→ 接入 ${esc(l.after)}` : "→ （未接入）"}
            </div>`
          )
          .join("");
      });
    }

    // RIBs
    $("ribs").innerHTML = step.vteps
      .map((v) => {
        const routes = step.ribs[v.id] || [];
        const rows = routes.length
          ? routes
              .map(
                (r) => `<tr>
                    <td>${r.vni}</td>
                    <td><code>${esc(r.mac)}</code></td>
                    <td>${esc(r.origin)}</td>
                    <td>${r.seq}</td>
                    <td class="dim">步${r.received_step}</td>
                  </tr>`
              )
              .join("")
          : `<tr><td colspan="5" class="empty">（RIB 为空）</td></tr>`;
        return `<div class="rib-block">
            <h3>${esc(v.id)} <span class="dim">${esc(v.ip)}</span></h3>
            <table class="data">
              <thead><tr><th>VNI</th><th>MAC</th><th>通告来源</th><th>移动序号</th><th>学习步</th></tr></thead>
              <tbody>${rows}</tbody>
            </table>
          </div>`;
      })
      .join("");

    // per-VTEP events of this step
    $("events").innerHTML = step.vteps
      .map((v) => {
        const evs = step.events[v.id] || [];
        if (!evs.length) return "";
        const items = evs
          .map((e) => {
            const cls = e.kind === "advertise" ? "adv" : "wd";
            const label = e.kind === "advertise" ? "通告" : "撤回";
            const effectMap = {
              installed: "新装入",
              updated: "更新（更高/同序号）",
              ignored_lower_seq: "忽略（序号更低）",
              withdrawn: "已撤回",
              no_match: "无匹配，忽略",
            };
            return `<li>
              <span class="badge ${cls}">${label}</span>
              VNI ${e.vni} · <code>${esc(e.mac)}</code> · 来源 ${esc(e.origin)}
              · seq ${e.seq} · <em>${esc(effectMap[e.effect] || e.effect)}</em>
            </li>`;
          })
          .join("");
        return `<div class="rib-block"><h3>${esc(v.id)} 收到的事件</h3><ul class="evlist">${items}</ul></div>`;
      })
      .filter(Boolean)
      .join("") || `<p class="empty">本步无 EVPN 控制面事件。</p>`;
  }

  // --------------------------------------------------------------------------
  // probe
  // --------------------------------------------------------------------------

  $("probe-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const vni = $("in-vni").value.trim();
    const mac = $("in-mac").value.trim();
    lastForm = { vni, mac };
    fetch(
      `/api/probe?step=${current}&vni=${encodeURIComponent(vni)}` +
      `&mac=${encodeURIComponent(mac)}`
    )
      .then((r) => r.json())
      .then((d) => (d.error ? renderProbeError(d.error) : renderProbe(d)))
      .catch((err) => renderProbeError(String(err)));
  });

  document.querySelectorAll(".chip").forEach((btn) =>
    btn.addEventListener("click", () => {
      $("in-vni").value = btn.dataset.vni;
      $("in-mac").value = btn.dataset.mac;
      lastForm = { vni: btn.dataset.vni, mac: btn.dataset.mac };
      $("probe-form").requestSubmit();
    })
  );

  function renderProbeError(msg) {
    $("probe-results").innerHTML =
      `<div class="probe-error">输入有误：${esc(msg)}</div>`;
  }

  function renderProbe(data) {
    const actualTxt = data.actual_vtep
      ? `${esc(data.actual_vtep)} 的 VNI ${data.vni}`
      : "该 (VNI, MAC) 当前无实际接入";
    const header = `<div class="probe-head">
        查询：VNI <strong>${data.vni}</strong> · MAC <code>${esc(data.mac)}</code>
        ｜数据面实际位置：<strong>${actualTxt}</strong>
      </div>`;
    const cards = data.results
      .map((r) => {
        const sel = r.selected_vtep
          ? `${esc(r.selected_vtep)}` +
            (r.selected_route
              ? ` <span class="dim">(seq ${r.selected_route.seq}，步${r.selected_route.received_step} 学到)</span>`
              : "")
          : `<span class="dim">无 — RIB 查空</span>`;
        const cls = r.delivered ? "ok" : "drop";
        const verdict = r.delivered
          ? `<span class="verdict ok">✔ 投递成功</span>`
          : `<span class="verdict drop">✘ 丢包：${esc(stageLabel(r.drop_stage))}</span>`;
        return `<div class="sender-card ${cls}">
            <h3>发端 ${esc(r.sender)} <span class="dim">${esc(VTEP_MAP[r.sender]?.ip || "")}</span></h3>
            <p>选中的目的 VTEP：${sel}</p>
            <p>${verdict}</p>
            <p class="detail">${esc(r.detail)}</p>
          </div>`;
      })
      .join("");
    $("probe-results").innerHTML = header + `<div class="sender-grid">${cards}</div>`;
  }

  function stageLabel(stage) {
    return {
      ingress_lookup_miss: "入向 RIB 查空（首个丢包环节：入端封装失败）",
      egress_vni_miss: "出端 VNI 接入查空（首个丢包环节：解封装后丢弃）",
    }[stage] || stage;
  }

  // initial load
  gotoStep(0);

  // runtime diagnostics (bounded-state / replay-step counters)
  fetch("/api/runtime")
    .then((r) => r.json())
    .then((d) => {
      $("runtime-info").textContent =
        `｜${d.steps} 步 · 常驻状态 ${d.resident_states}/${d.resident_state_limit}` +
        ` · 单次最多重放 ${d.max_replay_steps} 步（实测 ${Math.max(d.max_step_replay, d.max_probe_replay)}）` +
        ` · 接入流水 ${d.attachment_log_entries} 条 ×${d.attachment_log_copies}` +
        ` · 数据源 ${d.source}`;
    })
    .catch(() => {});
})();
