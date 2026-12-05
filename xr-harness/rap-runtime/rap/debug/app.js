'use strict';
const $ = s => document.querySelector(s);
const pretty = x => SchemaForm.stringify(x);
const uid = () => globalThis.crypto?.randomUUID?.() || Date.now().toString(36) + Math.random().toString(36).slice(2);
const element = (tag, text, cls) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e; };
const treeOpen = new Map();
const MAP_ID = '__map__';
const mapMode = () => $('#device').value === MAP_ID;
let token, devices = [], current, method = 'Read', selected = new Set(), active, receipt, lastWrite, prefilling;
const capKey = c => JSON.stringify([c.instance_id, c.capability]);
const caps = () => (current?.describe.capabilities || []).filter(c => selected.has(capKey(c)));
function notice(message = '') { $('#notice').textContent = message; $('#notice').hidden = !message; }
async function api(path, data) {
  const response = await fetch('/api/' + path, {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Debug-Token': token}, body: JSON.stringify(data)});
  const value = await response.json();
  if (!response.ok) throw Error(value.error || response.statusText);
  return value;
}
function options(id) {
  $('#device').replaceChildren(...devices.map(d => { const o = element('option', d.label); o.value = d.id; return o; }));
  const map = element('option', 'RoboDojo Map'); map.value = MAP_ID; $('#device').append(map);
  if (id) $('#device').value = id;
}
function controls() {
  const busy = !!active || !!prefilling;
  for (const e of document.querySelectorAll('[data-method], #template, #read-mode, #rate, #timeout, #device, #discover, #connect button, #remove, #request-kind')) e.disabled = busy;
  $('#remove').disabled = busy || mapMode();
  for (const e of document.querySelectorAll('#tree input')) e.disabled = busy || e.closest('label').classList.contains('unavailable');
  $('#request').readOnly = busy;
  $('#parameter-fields').disabled = busy;
  $('#cancel').hidden = $('#cancel').disabled = !active?.started;
  $('#cancel').textContent = '取消原 ' + method;
  $('#send').disabled = busy || !current?.connected || !!$('#json-error').textContent || !$('#parameters').checkValidity();
  $('#read-rate').hidden = method !== 'Read' || $('#read-mode').value !== 'CONTINUOUS';
  $('#status').hidden = !lastWrite || !current?.describe.execution?.query;
  $('#status').disabled = busy || !lastWrite || !current?.describe.execution?.query;
  $('#download').hidden = !receipt;
  const hint = $('#rpc-target-hint');
  hint.hidden = !current?.connected || method === 'Describe' || selected.size > 0 || $('#request-kind').value === 'execution';
  hint.textContent = method === 'Read' ? '从能力树选择要读取的能力。' : '从能力树选择要写入的能力。';
}
function validate() {
  try { const v = JSON.parse($('#request').value); if (method === 'Write' ? !Array.isArray(v) || !v.length : !v || Array.isArray(v) || typeof v !== 'object') throw Error(method === 'Write' ? 'Write 使用非空消息数组；单次写入放一条消息。' : '请求必须为 JSON 对象。'); if (method === 'Write' && v.some(b => !b.control && !b.targets?.length)) throw Error('请选择写能力或执行控制。'); if (method === 'Write' && v.some(b => b.control) && (v.length !== 1 || v[0].targets?.length || !current?.describe.execution?.control)) throw Error('执行控制必须是独立单条 Write，且服务端允许控制。'); if (method === 'Read' && v.operation && (v.targets?.length || !current?.describe.execution?.query)) throw Error('执行查询不能混入设备目标，且服务端必须支持查询。'); $('#json-error').textContent = ''; }
  catch (e) { $('#json-error').textContent = e.message; }
  controls();
}
function inputSchema(cap) {
  const schema = structuredClone(cap.definition.input);
  const frames = cap.definition.semantics?.binding?.spatial?.cmd_frames;
  if (schema.properties?.cmd_frame && frames?.length) {
    schema.properties.cmd_frame.enum = frames;
    schema.properties.cmd_frame.default = cap.definition.semantics.binding.calibration.task_frame;
  }
  return schema;
}
function writeTarget(cap) {
  return {instance_id: cap.instance_id, capability: cap.capability, expected_binding_digest: cap.binding_digest,
    ...(cap.contract ? {expected_contract: cap.contract} : {}),
    ...(cap.definition.input.contentEncoding === 'binary' ? {data: '', encoding: cap.definition.semantics.encodings?.[0] || cap.definition.input.contentMediaType || ''} : {values: SchemaForm.initial(inputSchema(cap))})};
}
function prefillBinding(target) {
  const definitions = current?.describe.capabilities || [];
  const cap = definitions.find(c => capKey(c) === capKey(target));
  if (cap?.contract?.uri === 'rap://draft/arm-group/move-eef/v3') {
    const state = definitions.find(c => c.instance_id === target.instance_id
      && c.definition.access === 'read' && c.contract?.uri === 'rap://draft/arm-group/state/v3');
    return state ? {cap, state, group: true} : null;
  }
  // Explicit contract mappings: equal field shapes do not imply equal units/frames.
  const fields = {
    'rap://robodojo/move-joints/v3': ['joint_positions', 'joints_pos'],
    'rap://robodojo/move-eef/v3': ['target_pose', 'end_pose'],
  }[cap?.contract?.uri];
  const state = definitions.find(c => c.instance_id === target.instance_id && c.capability === 'state'
    && c.definition.access === 'read' && c.contract?.uri === 'rap://robodojo/arm-state/v2');
  return fields && state ? {cap, state, field: fields[0], source: fields[1]} : null;
}
async function fillFromState(targets) {
  if (active || prefilling || method !== 'Write') return;
  const draft = $('#request').value, owner = current.id;
  const bindings = targets.map(target => ({target, mapping: prefillBinding(target)}));
  if (bindings.some(b => !b.mapping)) throw Error('所选能力没有可直接复用的状态映射');
  const selectedStates = [...new Map(bindings.map(({mapping: {state}}) =>
    [capKey(state), {instance_id: state.instance_id, capability: state.capability}])).values()];
  const call = {id: uid(), abort: new AbortController()}; prefilling = call; controls(); notice();
  try {
    const response = await fetch('/api/call', {method: 'POST', signal: call.abort.signal,
      headers: {'Content-Type': 'application/json', 'X-Debug-Token': token},
      body: pretty({device: owner, method: 'rap.v3.RAP/Read',
        args: {targets: selectedStates, mode: 'ONCE', max_age_ms: 1000},
        call_id: call.id, timeout: 10, limit: 1})});
    if (!response.ok) throw Error((await response.json()).error || '读取状态失败');
    const events = (await response.text()).trim().split('\n').filter(Boolean).map(line => JSON.parse(line));
    const failure = events.find(e => e.kind === 'error');
    const finished = events.find(e => e.kind === 'finished');
    if (failure || !finished || finished.receipt.grpc_status !== 'OK')
      throw Error(failure?.error || finished?.receipt.error || '读取状态未正常结束');
    const frames = events.filter(e => e.kind === 'message').map(e => e.message);
    if (frames.length !== 1) throw Error('读取状态未返回唯一完整快照');
    const samples = frames[0].samples || [];
    // Validate every requested field before changing any draft target.
    const updates = bindings.map(({target, mapping: {cap, state, field, source, group}}) => {
      const matches = samples.filter(s => capKey(s.target) === capKey(state));
      if (matches.length !== 1) throw Error('状态快照缺失或重复：' + state.instance_id);
      const values = matches[0].values, value = values?.[source];
      if (group) {
        const spatial = cap.definition.semantics.binding.spatial;
        if (!values?.calibrated || !spatial.cmd_frames.includes(values.task_frame)
          || matches[0].frame_id !== values.task_frame) throw Error('状态参考系不可用于该动作');
        const arms = structuredClone(target.values.arms || {});
        for (const side of ['left', 'right']) {
          const arm = values.arms?.[side], pose = arm?.pose;
          if (arm?.reference_frame !== values.task_frame || arm?.tcp_frame !== spatial.tcp_frames[side]
            || !Array.isArray(pose) || pose.length !== 7 || !pose.every(Number.isFinite)
            || Math.hypot(...pose.slice(3)) === 0) throw Error('状态 TCP 或姿态不匹配：' + side);
          arms[side] = {...arms[side], pose: structuredClone(pose)};
        }
        // Coordinates and their reference frame are replaced together.
        return {target, patch: {cmd_frame: values.task_frame, arms}};
      }
      const schema = cap.definition.input.properties[field];
      if (!Array.isArray(value) || !value.length || !value.every(Number.isFinite)
        || value.length < (schema.minItems || 0) || value.length > (schema.maxItems || Infinity))
        throw Error('状态字段无效：' + state.instance_id + '.' + source);
      if (field === 'target_pose' && (values.tcp_frame !== cap.definition.semantics.target_frame
        || Math.hypot(...value.slice(3)) === 0)) throw Error('末端状态的 TCP 或姿态不匹配');
      return {target, patch: {[field]: structuredClone(value)}};
    });
    if (current?.id !== owner || method !== 'Write' || $('#request').value !== draft)
      throw Error('参数已变化，请重新读取状态');
    for (const {target, patch} of updates) target.values = {...target.values, ...patch};
  } catch (e) {
    await api('cancel', {call_id: call.id}).catch(() => {});
    throw e;
  } finally { if (prefilling === call) prefilling = null; controls(); }
}
function template(preserve = false) {
  const chosen = caps(); let previous;
  try { previous = JSON.parse($('#request').value); } catch (_) { /* Start a new draft. */ }
  let request = {};
  if (method === 'Read') request = {targets: chosen.map(c => ({instance_id: c.instance_id, capability: c.capability})), mode: $('#read-mode').value, ...($('#read-mode').value === 'CONTINUOUS' ? {rate_hz: Number($('#rate').value)} : {}), options: preserve ? previous?.options || {} : {}};
  if (method === 'Write') {
    const batches = preserve && Array.isArray(previous) ? previous : [{request_id: uid(), sequence: '1', targets: []}];
    request = batches.map(batch => ({...batch, targets: chosen.map(c => batch.targets?.find(t => capKey(t) === capKey(c)) || writeTarget(c))}));
  }
  if ($('#request-kind').value === 'execution') {
    const query = lastWrite || {request_id: ''};
    if (method === 'Read') request = {operation: query, mode: $('#read-mode').value};
    if (method === 'Write') request = [{request_id: uid(), sequence: '1', control: {cancel: query}}];
  }
  $('#request').value = pretty(request); renderForm(); validate();
}
function renderForm() {
  let request;
  try { request = JSON.parse($('#request').value); } catch (_) { return; }
  const root = $('#parameter-fields'); root.replaceChildren();
  const update = () => { $('#request').value = pretty(request); validate(); };
  const card = (title, note) => { const box = element('section', undefined, 'parameter-card'); box.append(element('h3', title)); if (note) box.append(element('p', note, 'hint')); root.append(box); return box; };
  const definition = target => current?.describe.capabilities.find(c => capKey(c) === capKey(target));
  if (method === 'Describe') return;
  const querySchema = {oneOf: ['request_id', 'operation_id'].map(key => ({type: 'object', additionalProperties: false, properties: {[key]: {type: 'string', minLength: 1, maxLength: 128}}, required: [key]}))};
  if (method === 'Read' && request.operation) {
    card('执行查询').append(SchemaForm.editor(querySchema, request.operation, v => { request.operation = v; update(); }, 'operation'));
    return;
  }
  if (method === 'Write' && request[0]?.control) {
    const schema = {oneOf: ['cancel', 'pause', 'resume'].map(key => ({type: 'object', additionalProperties: false, properties: {[key]: querySchema}, required: [key]}))};
    card('执行控制').append(SchemaForm.editor(schema, request[0].control, v => { request[0].control = v; update(); }, 'control'));
    return;
  }
  if (method === 'Write' && Array.isArray(request)) {
    if (request.length === 1 && !request[0].targets?.length) return;
    request.forEach((batch, index) => {
      const heading = element('div', undefined, 'batch-heading'); heading.append(element('strong', '批次 ' + batch.sequence));
      const fillButton = (label, targets) => {
        const button = element('button', label); button.type = 'button';
        button.onclick = guard(async () => { await fillFromState(targets); update(); renderForm(); controls(); });
        return button;
      };
      if (batch.targets?.length > 1 && batch.targets.every(prefillBinding))
        heading.append(fillButton('Read 全部状态', batch.targets));
      if (request.length > 1) { const remove = element('button', '删除批次'); remove.type = 'button'; remove.onclick = () => { request.splice(index, 1); request.forEach((b, i) => b.sequence = String(i + 1)); update(); renderForm(); }; heading.append(remove); }
      root.append(heading);
      for (const target of batch.targets || []) {
        const cap = definition(target), name = target.instance_id + '.' + target.capability;
        if (!cap) { card(name, 'Describe 中未找到此能力；请刷新发现或在高级 JSON 中检查目标。'); continue; }
        const box = card(name);
        if (prefillBinding(target)) {
          const heading = element('div', undefined, 'parameter-heading');
          heading.append(box.querySelector('h3'), fillButton('Read 当前状态', [target]));
          box.prepend(heading);
        }
        if (cap.definition.input.contentEncoding === 'binary') {
          const input = element('input'); input.type = 'file'; input.setAttribute('aria-label', name + ' · 数据文件'); input.required = !target.data;
          const info = element('p', target.data ? '已加载数据' : '未选择文件', 'hint');
          input.onchange = guard(async () => {
            const file = input.files[0]; if (!file) return;
            const limit = cap.definition.semantics.max_chunk_bytes || 2 * 1024 * 1024;
            input.setCustomValidity(file.size > limit ? `单块最多 ${limit} 字节` : ''); if (!input.checkValidity()) { controls(); return; }
            const data = await new Promise((resolve, reject) => { const reader = new FileReader(); reader.onload = () => resolve(reader.result.split(',')[1]); reader.onerror = () => reject(reader.error); reader.readAsDataURL(file); });
            target.data = data; delete target.values; input.required = !data; info.textContent = file.name + ' · ' + file.size + ' bytes'; update();
          });
          box.append(input, info, SchemaForm.editor({type: 'string', ...(cap.definition.semantics.encodings?.length ? {enum: cap.definition.semantics.encodings} : {})}, target.encoding, v => { target.encoding = v; update(); }, name + '.encoding'));
        } else {
          const schema = inputSchema(cap);
          if (schema.properties?.joint_positions) {
            schema.properties.joint_positions['x-item-label'] = '关节';
            if (cap.definition.semantics?.joint_unit === 'rad') schema.properties.joint_positions.title = 'joint_positions（rad）';
          }
          box.append(SchemaForm.editor(schema, target.values, v => { target.values = v; delete target.data; update(); }, name));
        }
      }
    });
    if (request.length && request.length < 100 && request[0].targets?.length) {
      const add = element('button', '＋ 复制为下一批'); add.type = 'button'; add.onclick = () => { request.push({...structuredClone(request.at(-1)), sequence: String(request.length + 1)}); update(); renderForm(); }; root.append(add);
    }
  } else if (method === 'Read' && request && !Array.isArray(request)) {
    const chosen = (request.targets || []).map(definition).filter(Boolean);
    const schemas = new Set();
    for (const cap of chosen) {
      const schema = cap.definition.read_options || {type: 'object', additionalProperties: false};
      if (schemas.has(pretty(schema))) continue; schemas.add(pretty(schema));
      if (!Object.keys(schema.properties || {}).length && schema.additionalProperties === false) continue;
      const box = card(cap.instance_id + '.' + cap.capability + ' · 读取选项');
      box.append(SchemaForm.editor(schema, request.options || {}, v => { request.options = v; update(); }, 'options'));
    }
  }
}
function syncFromJSON() {
  validate();
  if ($('#json-error').textContent) return;
  const request = JSON.parse($('#request').value);
  $('#request-kind').value = (method === 'Read' ? !!request.operation : method === 'Write' && !!request[0]?.control) ? 'execution' : 'device';
  selected = new Set((method === 'Write' ? request.flatMap(b => b.targets || []) : request.targets || []).map(capKey));
  if (method === 'Read') { $('#read-mode').value = request.mode === 'CONTINUOUS' || request.mode === 1 ? 'CONTINUOUS' : 'ONCE'; $('#rate').value = request.rate_hz || 5; }
  tree(); contracts(); renderForm(); controls();
}
function contracts() {
  const selected = caps();
  $('#contract-panel').hidden = !selected.length;
  $('#contracts').textContent = selected.length ? pretty({
    instances: selected,
    contracts: (current.describe.contracts || []).filter(c => selected.some(s => s.contract?.uri === c.identity.uri)),
    catalogue_entries: (current.describe.catalogue_entries || []).filter(e => selected.some(s => s.contract?.uri === e.contract.uri)),
    relations: current.describe.relations || [],
    frames: current.describe.frames || [],
    transforms: current.describe.transforms || [],
    resources: current.describe.resources || [],
  }) : '选择设备上的能力后查看公共契约、实例参数和空间关系。';
}
function tree() {
  if (mapMode()) { MapView.tree(); return; }
  const root = $('#tree'); root.replaceChildren();
  $('#counts').textContent = '';
  const description = current?.describe; if (!current?.connected || !description) return;
  const search = $('#search').value.trim().toLowerCase();
  const build = (device, depth) => {
    const capabilities = description.capabilities.filter(c => c.instance_id === device.instance_id);
    const children = description.devices.filter(d => d.parent_id === device.instance_id).map(d => build(d, depth + 1)).filter(Boolean);
    const matches = device.instance_id.toLowerCase().includes(search);
    const visible = capabilities.filter(c => matches || c.capability.toLowerCase().includes(search));
    if (search && !matches && !visible.length && !children.length) return null;
    const branch = element('details', undefined, 'device-node'); branch.dataset.node = device.instance_id;
    branch.open = !!search || (treeOpen.get(device.instance_id) ?? depth < 2);
    branch.ontoggle = () => { if (!search && branch.isConnected) treeOpen.set(device.instance_id, branch.open); };
    const heading = element('summary', undefined, 'device-heading');
    heading.append(element('span', device.instance_id), element('small', device.type)); branch.append(heading);
    const body = element('div', undefined, 'tree-children');
    for (const cap of visible) {
      const allowed = $('#request-kind').value !== 'execution' && cap.definition.access === method.toLowerCase();
      const row = element('label', undefined, 'cap' + (allowed ? '' : ' unavailable'));
      const checkbox = element('input'); checkbox.type = 'checkbox'; checkbox.checked = selected.has(capKey(cap)); checkbox.disabled = !allowed || !!active || !!prefilling;
      checkbox.setAttribute('aria-label', cap.instance_id + '.' + cap.capability);
      checkbox.onchange = () => { if (checkbox.checked) selected.add(capKey(cap)); else selected.delete(capKey(cap)); template(true); contracts(); };
      row.title = cap.definition.summary; row.append(checkbox, element('span', cap.capability), element('small', cap.definition.access)); body.append(row);
    }
    if (!capabilities.length && !children.length) body.append(element('span', '结构节点，无独立能力', 'structural'));
    body.append(...children);
    const link = element('a', '节点声明 ↗', 'node-link'); link.href = '/api/nodes/' + current.id + current.node_map.nodes.find(n => n.instance_id === device.instance_id).url; link.target = '_blank'; link.rel = 'noopener'; body.append(link);
    branch.append(body); return branch;
  };
  root.append(...description.devices.filter(d => !d.parent_id).map(d => build(d, 0)).filter(Boolean));
  $('#counts').textContent = description.devices.length + ' 节点';
}
function selectMethod(value) {
  method = value; selected.clear();
  $('#rpc-request').dataset.rpcMethod = method;
  for (const b of document.querySelectorAll('[data-method]')) b.setAttribute('aria-pressed', String(b.dataset.method === method));
  $('#request-kind-panel').hidden = method === 'Describe';
  $('#request-kind-label').textContent = method === 'Read' ? '读取对象' : '写入对象';
  $('#request-kind').value = 'device';
  $('#request-kind option[value=execution]').disabled = !current?.describe.execution?.[method === 'Read' ? 'query' : 'control'];
  $('#read-settings').hidden = method !== 'Read';
  $('#send').textContent = '发送 ' + method; template(); tree(); contracts();
}
async function discover() {
  VideoPreview.configure(null);
  notice(); current = null; selected.clear(); lastWrite = null; controls();
  const catalog = mapMode();
  $('#rpc-workspace').hidden = catalog; $('#map-workspace').hidden = !catalog;
  $('#discover').textContent = catalog ? '刷新目录' : '刷新 Describe';
  $('#search').value = '';
  if (catalog) { $('#identity').textContent = '完整 Map · 只读目录 · 不连接设备'; await MapView.load(); return; }
  tree(); contracts();
  if (!$('#device').value) { tree(); return; }
  current = await api('discover', {device: $('#device').value});
  $('#identity').textContent = current.connected ? current.describe.runtime_id + ' · RAP ' + current.describe.protocol_version + ' · ' + current.describe.capabilities.length + ' 能力' : '连接失败';
  if (current.connected && current.describe.status) {
    const status = current.describe.status;
    $('#identity').textContent += ' · ' + (status.healthy ? '健康' : '异常') + ' · ' + (status.busy ? '忙碌' : '空闲');
    if (status.control_error) notice(status.control_error);
  }
  if (current.errors.length) notice(current.errors.join('\n'));
  VideoPreview.configure(current.connected ? current : null);
  selectMethod(method);
}
function showMessage(message) {
  $('#latest').textContent = pretty(message);
  const op = message.operation?.control?.operation || message.operation;
  const row = element('div', undefined, 'event ' + (message.type || ''));
  row.append(element('time', new Date().toLocaleTimeString()), element('strong', message.type || (op ? '执行状态' : message.samples ? 'frame ' + message.sequence : 'description')), element('span', op ? `${op.status} · accepted ${op.accepted_sequence || 0} / executed ${op.executed_sequence || 0}${op.error ? ' · ' + op.error : ''}` : message.samples ? message.samples.map(s => s.target.instance_id + '.' + s.target.capability).join(', ') : `${message.devices?.length || 0} 节点`));
  $('#events').prepend(row); while ($('#events').children.length > 100) $('#events').lastChild.remove();
  if (op) { $('#result-status').textContent = op.status; $('#result-summary').textContent = 'operation_id: ' + op.operation_id + ' · request_id: ' + op.request_id; }
  if (message.samples) {
    $('#previews').replaceChildren();
    for (const sample of message.samples) {
      const streams = sample.values?.streams || (sample.values?.url || sample.values?.endpoint ? [sample.values] : []);
      for (const stream of streams) {
        let url; try {
          if (stream.url) url = new URL(stream.url);
          else if (stream.endpoint?.startsWith('/') && Number.isInteger(stream.port) && stream.port > 0 && stream.port < 65536) {
            url = new URL('http://' + current.address); url.port = String(stream.port); url.pathname = stream.endpoint;
          } else continue;
        } catch (_) { continue; }
        if (!['http:', 'https:'].includes(url.protocol)) continue;
        const link = element('a', (stream.instance_id || sample.target.instance_id) + ' · ' + stream.transport + ' / ' + stream.encoding);
        link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer';
        $('#previews').append(link);
      }
    }
    const images = message.samples.flatMap(s => s.encoding === 'application/json' && Array.isArray(s.values?.images) ? s.values.images : [s]);
    for (const sample of images) {
      if (!sample.data) continue;
      const name = sample.target.instance_id + '.' + sample.target.capability;
      if (['png', 'jpeg', 'jpg'].includes(sample.encoding.toLowerCase())) {
        const figure = element('figure'), img = element('img'); img.src = `data:image/${sample.encoding.toLowerCase() === 'png' ? 'png' : 'jpeg'};base64,${sample.data}`; img.alt = name; figure.append(img, element('figcaption', name)); $('#previews').append(figure);
      }
      const download = element('a', '下载 ' + name + ' (' + sample.encoding + ')'); download.href = 'data:application/octet-stream;base64,' + sample.data; download.download = name + '.' + sample.encoding.replace(/[^a-z0-9]/gi, '_'); $('#previews').append(download);
    }
  }
}
async function send() {
  if (active || prefilling || mapMode() || !current?.connected) return;
  if (!$('#parameters').reportValidity()) return;
  const args = JSON.parse($('#request').value);
  if (method === 'Write') {
    // Each explicit click is a new operation; never silently retry a motion.
    const requestId = uid();
    for (const batch of args) batch.request_id = requestId;
    $('#request').value = pretty(args);
  }
  notice(); receipt = null; $('#download').disabled = true; $('#events').replaceChildren(); $('#previews').replaceChildren(); $('#latest').textContent = '—';
  const call = {id: uid(), started: false}; active = call; controls(); $('#result-status').textContent = '连接中';
  if (method === 'Write' && !args[0].control) lastWrite = {request_id: args[0].request_id};
  $('#result-summary').textContent = '';
  try {
    const response = await fetch('/api/call', {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Debug-Token': token}, body: pretty({device: current.id, method: 'rap.v3.RAP/' + method, args, call_id: call.id, timeout: Number($('#timeout').value), limit: 100})});
    if (!response.ok) throw Error((await response.json()).error);
    const reader = response.body.getReader(), decoder = new TextDecoder(); let buffer = '', finished = false;
    while (true) {
      const {done, value} = await reader.read(); buffer += decoder.decode(value, {stream: !done});
      let end;
      while ((end = buffer.indexOf('\n')) >= 0) {
        const event = JSON.parse(buffer.slice(0, end)); buffer = buffer.slice(end + 1);
        if (event.kind === 'started') { call.started = true; $('#result-status').textContent = '运行中'; controls(); }
        if (event.kind === 'message') showMessage(event.message);
        if (event.kind === 'error') throw Error(event.error);
        if (event.kind === 'finished') {
          finished = true; receipt = event.receipt; $('#download').disabled = false;
          const finalOp = receipt.response?.messages?.at(-1)?.operation;
          $('#result-status').textContent = receipt.grpc_status === 'OK' ? (finalOp?.status || '读取完成') : receipt.grpc_status;
          if (receipt.error) notice(receipt.error);
          if (receipt.grpc_status === 'CANCELLED' && method === 'Write') notice('已取消原 Write。点击“查询上次 Write 状态”核对服务端收尾；取消本身不代表设备已停止。');
          $('#result-summary').textContent += ` · ${receipt.duration_ms} ms${receipt.truncated ? ' · 记录仅保留最近部分消息' : ''}`;
        }
      }
      if (done) break;
    }
    if (!finished) throw Error('反馈连接中断；操作结果未知，请通过 Read.operation 查询执行状态。');
  } catch (e) { notice(e.message); $('#result-status').textContent = '错误'; if (call.started) await api('cancel', {call_id: call.id}).catch(() => {}); }
  finally { active = null; tree(); controls(); }
}
function guard(fn) { return async e => { try { await fn(e); } catch (error) { notice(error.message); controls(); } }; }
for (const button of document.querySelectorAll('[data-method]')) button.onclick = () => selectMethod(button.dataset.method);
$('#template').onclick = () => template();
$('#request-kind').onchange = () => { selected.clear(); template(); tree(); contracts(); };
$('#parameters').onsubmit = e => e.preventDefault();
for (const event of ['input', 'change', 'click']) $('#parameters').addEventListener(event, controls);
for (const [id, open] of [['expand-tree', true], ['collapse-tree', false]]) $('#' + id).onclick = () => { if (mapMode()) { MapView.expand(open); return; } for (const d of current?.describe.devices || []) treeOpen.set(d.instance_id, open); tree(); };
$('#request').oninput = syncFromJSON;
$('#search').oninput = tree;
$('#read-mode').onchange = $('#rate').onchange = guard(() => { const request = JSON.parse($('#request').value); request.mode = $('#read-mode').value; if (request.mode === 'CONTINUOUS') request.rate_hz = Number($('#rate').value); else delete request.rate_hz; $('#request').value = pretty(request); validate(); });
$('#discover').onclick = $('#device').onchange = guard(discover);
$('#connect').onsubmit = guard(async e => { e.preventDefault(); const device = await api('devices', {address: $('#address').value.trim(), tls: $('#tls').checked}); devices = (await (await fetch('/api/config')).json()).devices; options(device.id); await discover(); });
$('#remove').onclick = guard(async () => { await api('devices/remove', {device: $('#device').value}); devices = devices.filter(d => d.id !== $('#device').value); options(); await discover(); });
$('#send').onclick = guard(send);
$('#cancel').onclick = guard(async () => { const result = await api('cancel', {call_id: active.id}); if (!result.cancelled) notice('调用已结束或已取消，请查看反馈。'); });
$('#status').onclick = guard(async () => { selectMethod('Read'); $('#request').value = pretty({operation: lastWrite, mode: 'CONTINUOUS'}); syncFromJSON(); await send(); });
$('#download').onclick = () => { const url = URL.createObjectURL(new Blob([pretty(receipt)], {type: 'application/json'})); const a = element('a'); a.href = url; a.download = 'rap-' + receipt.call_id + '.json'; a.click(); setTimeout(() => URL.revokeObjectURL(url), 1000); };
VideoPreview.init({getToken: () => token, uid});
window.addEventListener('pagehide', () => { VideoPreview.stop(); for (const call of [active?.started ? active : null, prefilling].filter(Boolean)) fetch('/api/cancel', {method: 'POST', keepalive: true, headers: {'Content-Type': 'application/json', 'X-Debug-Token': token}, body: pretty({call_id: call.id})}); });
(async () => {
  const config = await (await fetch('/api/config')).json();
  token = config.csrf;
  devices = config.devices;
  const machine = new URLSearchParams(location.search).get('machine');
  let selectedId;
  let error;
  if (machine) {
    try {
      const device = await api('platform-device', {machine});
      if (!devices.some(item => item.id === device.id)) devices.push(device);
      selectedId = device.id;
    } catch (err) {
      selectedId = MAP_ID;
      error = err;
    }
  }
  options(selectedId);
  selectMethod('Read');
  await discover();
  if (error) notice(error.message);
})().catch(e => notice(e.message));
