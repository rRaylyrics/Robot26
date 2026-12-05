'use strict';
// DOM editors for the JSON Schema vocabulary used in Describe. No device names.
const SchemaForm = (() => {
  const el = (tag, text, cls) => { const e = document.createElement(tag); if (text !== undefined) e.textContent = text; if (cls) e.className = cls; return e; };
  const owns = (o, k) => Object.prototype.hasOwnProperty.call(o || {}, k);
  const branches = s => s.oneOf || s.anyOf;
  function decimal(value) {
    const text = String(value);
    if (!Number.isFinite(value) || !/[eE]/.test(text)) return text;
    const [mantissa, exponent] = text.toLowerCase().split('e');
    const sign = mantissa.startsWith('-') ? '-' : '';
    const unsigned = mantissa.replace(/^-/, ''), digits = unsigned.replace('.', '');
    const point = unsigned.split('.')[0].length + Number(exponent);
    if (point <= 0) return sign + '0.' + '0'.repeat(-point) + digits;
    if (point >= digits.length) return sign + digits + '0'.repeat(point - digits.length);
    return sign + digits.slice(0, point) + '.' + digits.slice(point);
  }
  function stringify(value) {
    // Expand numeric tokens only. Quoted IDs, timestamps and schema text stay intact.
    return JSON.stringify(value, null, 2).replace(/"(?:\\.|[^"\\])*"|-?\d+(?:\.\d+)?[eE][+-]?\d+/g,
      token => token.startsWith('"') ? token : decimal(Number(token)));
  }
  function variant(schema, index) {
    const choice = branches(schema)[index];
    const {oneOf, anyOf, ...base} = schema;
    const properties = {...base.properties, ...choice.properties};
    const alternativeKeys = branches(schema).flatMap(b => b.required || []);
    for (const key of alternativeKeys) if (!(choice.required || []).includes(key) && !(base.required || []).includes(key)) delete properties[key];
    return {...base, ...choice, properties, required: [...(base.required || []), ...(choice.required || [])]};
  }
  function initial(schema = {}) {
    if (owns(schema, 'const')) return structuredClone(schema.const);
    if (owns(schema, 'default')) return structuredClone(schema.default);
    if (branches(schema)) return initial(variant(schema, 0));
    if (schema.type === 'object' || schema.properties) return Object.fromEntries((schema.required || []).map(k => [k, initial(schema.properties?.[k])]));
    if (schema.type === 'array') return Array.from({length: schema.minItems || 0}, (_, i) => initial(schema.prefixItems?.[i] || schema.items || {}));
    return null;
  }
  function editor(schema = {}, value, change, name = '值') {
    const root = el('div', undefined, 'schema-editor');
    if (branches(schema)) {
      const choices = branches(schema);
      let index = choices.findIndex(s => (s.required || []).length && s.required.every(k => owns(value, k)));
      if (index < 0) index = 0;
      const select = el('select'); select.setAttribute('aria-label', name + ' · 选择类型');
      choices.forEach((s, i) => { const option = el('option', s.title || s.required?.join(' + ') || `选项 ${i + 1}`); option.value = i; select.append(option); });
      select.value = index;
      const body = el('div');
      const draw = () => body.replaceChildren(editor(variant(schema, index), value, v => { value = v; change(v); }, name));
      select.onchange = () => { index = Number(select.value); value = initial(variant(schema, index)); change(value); draw(); };
      root.append(select, body); draw(); return root;
    }
    if (owns(schema, 'const')) { root.append(el('code', JSON.stringify(schema.const))); return root; }
    if (schema.enum || schema.type === 'boolean') {
      const values = schema.enum || [true, false];
      const select = el('select'); select.required = true; select.setAttribute('aria-label', name);
      const blank = el('option', '请选择'); blank.value = ''; select.append(blank);
      values.forEach((v, i) => { const option = el('option', typeof v === 'boolean' ? (v ? '是 / true' : '否 / false') : String(v)); option.value = i; select.append(option); });
      const index = values.findIndex(v => JSON.stringify(v) === JSON.stringify(value)); select.value = index < 0 ? '' : String(index);
      select.onchange = () => change(select.value === '' ? null : values[Number(select.value)]);
      root.append(select); return root;
    }
    const type = schema.type || (schema.properties ? 'object' : Array.isArray(value) ? 'array' : value !== null && value !== undefined ? typeof value : 'string');
    if (type === 'object') {
      let object = value && typeof value === 'object' && !Array.isArray(value) ? {...value} : {};
      const set = (key, v) => { if (v === undefined) delete object[key]; else object[key] = v; change({...object}); };
      const properties = schema.properties || {};
      const keys = Object.keys(properties).sort((a, b) => Number((schema.required || []).includes(b)) - Number((schema.required || []).includes(a)));
      for (const key of keys) {
        const property = properties[key], required = (schema.required || []).includes(key);
        const row = el('div', undefined, 'schema-field'), heading = el('div', undefined, 'field-heading');
        heading.append(el('span', property.title || key), el('small', required ? '必填' : '可选'));
        const body = el('fieldset'); body.className = 'field-body';
        const draw = () => { body.disabled = !required && !owns(object, key); body.hidden = body.disabled; body.replaceChildren(editor(property, object[key], v => set(key, v), name + '.' + key)); };
        if (!required) {
          const label = el('label', undefined, 'include-field'); const enabled = el('input'); enabled.type = 'checkbox'; enabled.checked = owns(object, key); enabled.setAttribute('aria-label', '启用 ' + name + '.' + key);
          enabled.onchange = () => { set(key, enabled.checked ? initial(property) : undefined); draw(); };
          label.append(enabled, el('span', '填写')); heading.append(label);
        }
        row.append(heading);
        if (property.description) { const hint = el('details', undefined, 'field-description'); hint.append(el('summary', '说明'), el('p', property.description)); row.append(hint); }
        const constraints = ['minimum', 'exclusiveMinimum', 'maximum', 'exclusiveMaximum', 'minItems', 'maxItems'].filter(k => owns(property, k)).map(k => `${k}: ${property[k]}`);
        if (constraints.length) row.append(el('small', constraints.join(' · '), 'muted'));
        row.append(body); root.append(row); draw();
      }
      // Additional object keys also use typed editors (e.g. environment reset options).
      if (schema.additionalProperties !== false) {
        const extras = el('div'), add = el('div', undefined, 'extra-field toolbar');
        const key = el('input'); key.placeholder = '新增字段名'; key.setAttribute('aria-label', name + ' · 新增字段名');
        const typeSelect = el('select'); typeSelect.setAttribute('aria-label', name + ' · 字段类型');
        for (const t of ['string', 'number', 'boolean', 'object', 'array']) typeSelect.append(el('option', t));
        const types = new Map();
        const drawExtras = () => {
          extras.replaceChildren();
          for (const k of Object.keys(object).filter(k => !owns(properties, k))) {
            const row = el('div', undefined, 'schema-field'), heading = el('div', undefined, 'field-heading');
            const remove = el('button', '删除'); remove.type = 'button'; remove.onclick = () => { set(k, undefined); drawExtras(); };
            heading.append(el('span', k), remove); row.append(heading);
            const spec = typeof schema.additionalProperties === 'object' ? schema.additionalProperties : {type: types.get(k) || (Array.isArray(object[k]) ? 'array' : object[k] === null ? 'string' : typeof object[k])};
            row.append(editor(spec, object[k], v => set(k, v), name + '.' + k)); extras.append(row);
          }
        };
        const button = el('button', '添加字段'); button.type = 'button'; button.onclick = () => {
          const k = key.value.trim(); key.setCustomValidity(!k || owns(object, k) || owns(properties, k) || ['__proto__', 'constructor', 'prototype'].includes(k) ? '请填写未使用的字段名' : '');
          if (!key.reportValidity()) return;
          types.set(k, typeSelect.value); const spec = typeof schema.additionalProperties === 'object' ? schema.additionalProperties : {type: typeSelect.value}; set(k, initial(spec)); key.value = ''; drawExtras();
        };
        key.oninput = () => key.setCustomValidity(''); add.append(key, typeSelect, button); root.append(extras, add); drawExtras();
      } else if (!keys.length) root.append(el('p', '无需参数', 'hint'));
      return root;
    }
    if (type === 'array') {
      let array = Array.isArray(value) ? [...value] : initial(schema) || [];
      const rows = el('div', undefined, 'array-items');
      const draw = () => {
        rows.replaceChildren();
        array.forEach((v, i) => {
          const row = el('div', undefined, 'array-item');
          if (schema['x-item-label']) row.classList.add('named-array-item');
          row.append(el('span', schema['x-item-label'] ? schema['x-item-label'] + ' ' + (i + 1) : `[${i}]`, 'muted'));
          const itemName = schema['x-item-label'] ? `${name} · ${schema['x-item-label']} ${i + 1}` : `${name}[${i}]`;
          row.append(editor(schema.prefixItems?.[i] || schema.items || {type: 'string'}, v, x => { array[i] = x; change([...array]); }, itemName));
          if (schema.minItems !== schema.maxItems || schema.minItems === undefined) {
            const remove = el('button', '−'); remove.type = 'button'; remove.setAttribute('aria-label', `删除 ${name}[${i}]`); remove.disabled = array.length <= (schema.minItems || 0);
            remove.onclick = () => { array.splice(i, 1); change([...array]); draw(); }; row.append(remove);
          }
          rows.append(row);
        });
        if (array.length < (schema.maxItems ?? Infinity)) { const add = el('button', '＋ 添加一项'); add.type = 'button'; add.onclick = () => { array.push(initial(schema.items || {})); change([...array]); draw(); }; rows.append(add); }
      };
      root.append(rows); draw(); return root;
    }
    const input = el('input'); input.setAttribute('aria-label', name); input.required = true;
    const numeric = type === 'number' || type === 'integer'; input.type = numeric ? 'number' : 'text';
    input.value = numeric && typeof value === 'number' ? decimal(value) : value ?? '';
    if (numeric) {
      input.step = schema.multipleOf || (type === 'integer' ? 1 : 'any');
      if (schema.minimum !== undefined) input.min = schema.minimum;
      if (schema.maximum !== undefined) input.max = schema.maximum;
      input.title = input.value;
      input.onblur = () => {
        if (input.value !== '' && Number.isFinite(input.valueAsNumber)) input.value = decimal(input.valueAsNumber);
        input.title = input.value;
      };
    } else {
      if (schema.minLength !== undefined) input.minLength = schema.minLength;
      if (schema.maxLength !== undefined) input.maxLength = schema.maxLength;
      if (schema.pattern) input.pattern = schema.pattern;
    }
    input.oninput = () => {
      const v = numeric ? (input.value === '' ? null : input.valueAsNumber) : input.value;
      input.setCustomValidity(numeric && v !== null && ((schema.exclusiveMinimum !== undefined && v <= schema.exclusiveMinimum) || (schema.exclusiveMaximum !== undefined && v >= schema.exclusiveMaximum)) ? '数值必须在声明的开区间内' : '');
      change(v);
    };
    root.append(input); return root;
  }
  return {initial, editor, decimal, stringify};
})();
