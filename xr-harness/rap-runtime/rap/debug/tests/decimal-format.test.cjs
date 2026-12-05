const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const form = vm.runInNewContext(fs.readFileSync('rap/debug/schema-form.js', 'utf8') + '\nSchemaForm');
const values = [0, 1, -2, .1, 1e-9, -1.673021166048727e-10, 5.698201221093768e-6,
  1e21, -1.2345678901234568e25, Number.MIN_VALUE, -Number.MIN_VALUE, Number.MAX_VALUE,
  Number.EPSILON, Number.MAX_SAFE_INTEGER];
for (const number of values) {
  const text = form.decimal(number);
  assert.doesNotMatch(text, /[eE]/);
  assert.equal(Number(text), number); // Display expansion must round-trip without rounding.
}
assert.equal(form.decimal(1e-9), '0.000000001');
assert.equal(form.decimal(-1.673021166048727e-10), '-0.0000000001673021166048727');
const source = {values, id: '1e-9', escaped: 'say "1e-9" \\ 1e+21', '1e-8': 'unchanged', nested: {v: 3e-9}};
const json = form.stringify(source);
assert.deepEqual(JSON.parse(json), source); // Includes strings and escaped scientific-looking text.
assert.doesNotMatch(form.stringify(values), /[eE]/);
console.log('PASS: decimal display preserves numeric round-trips and quoted JSON content');
