'use strict';
// Offline, read-only directory. It has no device ID, channel or RPC action.
const MapView = (() => {
  const $ = s => document.querySelector(s);
  const el = (tag, text, cls) => { const n = document.createElement(tag); if (text !== undefined) n.textContent = text; if (cls) n.className = cls; return n; };
  const names = {robot:'机器人', computer:'计算机', environment:'环境', arm:'机械臂', joint:'关节', gripper:'夹爪', camera_group:'相机组', camera:'相机', microphone:'麦克风', speaker:'扬声器', display:'显示器', compute:'主机状态', joystick:'摇杆', keyboard:'键盘', pointer:'指针', trackpad:'触控板', base:'底盘', waist:'腰部', lift:'升降', head:'头部', axis:'轴'};
  let data, groups, selection, variantId, nodeId;
  const opened = new Map();
  const caps = r => r.variant.capabilities.filter(c => c.instance_id === r.device.instance_id);
  const refs = g => g.refs.filter(r => !$('#map-machine').value || r.variant.machine === $('#map-machine').value);
  const title = g => (names[g.type] || g.type) + ' · ' + g.type;
  function json(title, value, open = false) {
    const box = el('details', undefined, 'map-json'); box.open = open;
    box.append(el('summary', title), el('pre', value === undefined ? '源声明未提供；不推断默认支持或资源占用。' : JSON.stringify(value, null, 2)));
    return box;
  }
  function build() {
    groups = new Map();
    for (const variant of data.variants) {
      const devices = new Map(variant.devices.map(d => [d.instance_id, d]));
      for (const device of variant.devices) {
        let d = device; const types = [], path = [];
        while (d) { types.unshift(d.type); path.unshift(d.instance_id); d = devices.get(d.parent_id); }
        const key = types.join('/'), parent = types.slice(0, -1).join('/');
        if (!groups.has(key)) groups.set(key, {key, parent, type: device.type, refs: []});
        groups.get(key).refs.push({variant, device, path});
      }
    }
  }
  function detail() {
    const root = $('#map-detail'); root.replaceChildren();
    const g = groups.get(selection), available = g ? refs(g) : [];
    if (!available.length) { root.append(el('p', '选择左侧设备类型，查看各机型的实际节点和能力。', 'hint')); return; }
    root.append(el('h2', title(g)), el('p', '类型路径：' + g.key + '。此处仅用于归类，不表示实例 ID 相同或能力可互换。', 'hint'));
    const variants = [...new Map(available.map(r => [r.variant.id, r.variant])).values()];
    root.append(el('p', '支持变体：' + variants.map(v => v.label).join(' / '), 'map-support'));
    const bar = el('div', undefined, 'map-selectors');
    const variant = el('select'); variant.id = 'map-variant'; variant.setAttribute('aria-label', 'Map 机型变体');
    for (const v of variants) { const o = el('option', `${v.label} · RAP ${v.protocol_version}`); o.value = v.id; variant.append(o); }
    if (!variants.some(v => v.id === variantId)) variantId = variants[0].id;
    variant.value = variantId;
    variant.onchange = () => { variantId = variant.value; nodeId = null; detail(); };
    const vlabel = el('label', '机型变体'); vlabel.append(variant); bar.append(vlabel);
    const instances = available.filter(r => r.variant.id === variantId);
    if (!instances.some(r => r.device.instance_id === nodeId)) nodeId = instances[0].device.instance_id;
    const node = el('select'); node.id = 'map-node'; node.setAttribute('aria-label', 'Map 实际节点');
    for (const r of instances) { const o = el('option', r.path.join(' / ')); o.value = r.device.instance_id; node.append(o); }
    node.value = nodeId; node.onchange = () => { nodeId = node.value; detail(); };
    const nlabel = el('label', '实际节点'); nlabel.append(node); bar.append(nlabel); root.append(bar);
    const row = instances.find(r => r.device.instance_id === nodeId), v = row.variant;
    root.append(el('p', `节点 ID：${nodeId}　父节点：${row.device.parent_id || '顶层'}　协议：RAP ${v.protocol_version}`, 'map-path'));
    root.append(el('p', '实现：已实现 · 验证范围：' + v.verification, 'map-verification'));
    const source = el('p', undefined, 'hint'); source.append(el('span', `来源：${v.source.branch} @ ${v.source.revision.slice(0, 12)}　`));
    for (const file of v.source.files) {
      source.append(el('code', file), document.createTextNode('　'));
    }
    root.append(source, json('配置条件与来源记录', {configuration: v.configuration, source: v.source}));
    const capabilities = caps(row);
    if (!capabilities.length) root.append(el('p', '结构节点：源声明没有注册可调用能力。', 'hint'));
    for (const cap of capabilities) {
      const def = cap.definition, card = el('details', undefined, 'map-capability');
      card.dataset.capability = cap.capability;
      const direction = def.access || (def.kind === 'action' ? 'Motion · 写' : 'State · 读');
      const head = el('summary'); head.append(el('strong', cap.capability), el('span', direction, 'badge')); card.append(head);
      card.append(el('p', def.summary || '', 'hint'), el('p', `profile：${def.profile}　verification：${cap.verification || '未声明'}`, 'map-path'));
      card.append(json('输入 Schema', def.input, true), json('输出 Schema', def.output), json('读取选项 Schema', def.read_options),
        json('单位、坐标系与语义', def.semantics), json('依赖与资源', {dependencies: cap.dependencies ?? '未声明', dependencies_complete: cap.dependencies_complete ?? '未声明', resources: cap.resources ?? '未声明'}),
        json('契约与原始能力声明', {contract_id: cap.contract_id || '源版本未声明', capability: cap}));
      root.append(card);
    }
  }
  function tree() {
    if (!groups) return;
    const query = $('#search').value.toLowerCase().trim(), root = $('#tree'); root.replaceChildren();
    function branch(g) {
      const rows = refs(g), children = [...groups.values()].filter(x => x.parent === g.key).map(branch).filter(Boolean);
      const match = rows.some(r => [title(g), r.variant.label, r.path.join('/'), ...caps(r).map(c => c.capability)].join(' ').toLowerCase().includes(query));
      if (!rows.length || (!match && !children.length)) return null;
      const box = el('details', undefined, 'device-node'); box.dataset.mapPath = g.key;
      box.open = !!query || (opened.get(g.key) ?? true);
      box.ontoggle = () => { if (!query && box.isConnected) opened.set(g.key, box.open); };
      const heading = el('summary', undefined, 'device-heading');
      const button = el('button', title(g), 'map-node-button'); button.setAttribute('aria-pressed', String(selection === g.key));
      button.onclick = e => { e.preventDefault(); selection = g.key; nodeId = null; detail(); tree(); };
      heading.append(button, el('small', new Set(rows.map(r => r.variant.machine)).size + ' 机型'));
      box.append(heading); const body = el('div', undefined, 'tree-children'); body.append(...children); box.append(body); return box;
    }
    root.append(...[...groups.values()].filter(g => !g.parent).map(branch).filter(Boolean));
    if (!root.children.length) root.append(el('p', '没有匹配的节点或能力。', 'hint'));
    $('#counts').textContent = [...groups.values()].filter(g => refs(g).length).length + ' 类型路径';
  }
  async function load() {
    const response = await fetch('/api/map'); if (!response.ok) throw Error('Map 目录读取失败'); data = await response.json(); build();
    const machine = $('#map-machine'); machine.replaceChildren();
    for (const id of ['', ...data.machines]) { const o = el('option', id || '全部机型'); o.value = id; machine.append(o); }
    machine.onchange = () => { selection = [...groups.values()].find(g => refs(g).length)?.key; tree(); detail(); };
    $('#map-scope').textContent = data.scope;
    $('#map-version').textContent = `${data.machines.length} 类机型 · ${data.variants.length} 个变体 · 快照 ${data.generated_at.slice(0, 10)} · 非在线状态`;
    $('#map-coverage').replaceChildren(...data.variants.map(v => el('li', `${v.label} · RAP ${v.protocol_version} · ${v.devices.length} 节点 / ${v.capabilities.length} 能力 · ${v.source.revision.slice(0, 7)}`)));
    selection = selection && groups.has(selection) ? selection : 'robot'; tree(); detail();
  }
  return {load, tree, expand(open) { for (const g of groups.values()) opened.set(g.key, open); tree(); }};
})();
