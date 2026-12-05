const types = new Set(['object', 'array', 'string', 'number', 'integer', 'boolean', 'null']);

function excerpt(value, limit) {
    if (typeof value !== 'string') return '';
    const text = value.trim();
    return text.length > limit ? text.slice(0, limit - 1) + '…' : text;
}

function variants(schema) {
    const alternatives = schema?.anyOf ?? schema?.oneOf;
    return Array.isArray(alternatives) ? [schema, ...alternatives] : [schema];
}

function summarizeField(name, field, required) {
    const choices = variants(field);
    const declared = choices.flatMap(choice => choice?.type ?? []).filter(type => types.has(type));
    const result = { name, type: [...new Set(declared)].join(' | '), required };
    const description = excerpt(field?.description, 400);
    if (description) result.description = description;
    const values = field?.enum;
    if (name !== 'op' && Array.isArray(values)) {
        const printable = values.filter(value => typeof value === 'number' || typeof value === 'boolean' ||
            (typeof value === 'string' && value.length <= 120));
        if (printable.length) {
            result.values = printable.slice(0, 12);
            result.moreValues = values.length - result.values.length;
        }
    }
    // RAP read tools declare matching device/capability pairs. Keeping the pairs intact
    // avoids suggesting a cross-product of device and capability IDs.
    if (name === 'targets') {
        const items = choices.find(choice => choice?.type === 'array')?.items;
        const pairs = variants(items).map(choice => choice?.properties).filter(properties =>
            typeof properties?.instance_id?.const === 'string' && typeof properties?.capability?.const === 'string');
        if (pairs.length) {
            result.targets = pairs.slice(0, 8).map(pair => ({
                instance_id: pair.instance_id.const, capability: pair.capability.const,
            }));
            result.moreTargets = pairs.length - result.targets.length;
        }
    }
    return result;
}

/** Send only the small schema fields displayed by the operator console. */
export function summarizeTool(tool) {
    const schema = tool.inputSchema ?? {};
    const required = new Set(Array.isArray(schema.required) ? schema.required : []);
    const properties = schema.properties ?? {};
    const ops = properties.op?.enum;
    return {
        name: tool.name,
        description: excerpt(tool.description, 560),
        operations: Array.isArray(ops) ? ops.filter(op => typeof op === 'string') : [],
        fields: Object.entries(properties).map(([name, field]) => summarizeField(name, field, required.has(name))),
    };
}
