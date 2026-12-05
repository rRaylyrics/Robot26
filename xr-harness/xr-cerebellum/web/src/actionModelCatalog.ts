import type { VlaBackendOption, VlaCompatibility } from './api';
export interface ActionConnection { id: string; uri: string; label: string; variants: VlaBackendOption[] }
export interface ActionModelSource { id: string; label: string; connections: ActionConnection[]; variants: VlaBackendOption[] }

export function actionSourceId(option: VlaBackendOption): string {
  const family=String(option.model_family || '').toLowerCase().replace(/[\s_-]/g,'');
  if (['wall','wallx'].includes(family)) return 'wall-x';
  if (family==='wam') return 'wam';
  if (family && !['自定义','custom'].includes(family)) return String(option.model_family).toLowerCase().replace(/\s/g,'-');
  if (['harrix-msgpack','wallx-unified','wallx-public-v2'].includes(option.transport || 'harrix-msgpack')) return 'wall-x';
  if (option.transport?.startsWith('openpi')) return 'openpi';
  return String(option.model_family || option.id).toLowerCase().replace(/\s/g,'-');
}
export function actionConnectionLabel(option: VlaBackendOption): string {
  if (actionSourceId(option)!=='wall-x') return option.label;
  const legacy=/^2606\b|^wall\s*x\s*api$/i.test(option.label);
  return legacy ? (option.transport==='wallx-public-v2' ? 'WALL X API' : 'WALL X 自有服务') : option.label;
}
export function actionModelSources(options: VlaBackendOption[]): ActionModelSource[] {
  const groups=new Map<string,ActionModelSource>();
  for (const option of options) {
    const id=actionSourceId(option);
    if (!groups.has(id)) groups.set(id,{id,label:({'wall-x':'WALL X',openpi:'OpenPI',wam:'WAM'} as Record<string,string>)[id] || String(option.model_family || option.label),connections:[],variants:[]});
    const group=groups.get(id)!;
    let connection=group.connections.find(item=>item.uri===option.uri);
    if (!connection) { connection={id:option.id,uri:option.uri,label:actionConnectionLabel(option),variants:[]};group.connections.push(connection); }
    connection.variants.push(option);group.variants.push(option);
  }
  return [...groups.values()];
}
export function adaptedConnectionVariant(connection: ActionConnection,matches: VlaCompatibility[],preferred=''): VlaBackendOption {
  const usable=connection.variants.filter(option=>matches.some(match=>match.backend_id===option.id && match.compatible));
  return usable.find(option=>option.id===preferred) || usable[0] || connection.variants.find(option=>option.id===preferred) || connection.variants[0]!;
}

export function compatibleActionBackend(
  options: VlaBackendOption[], compatible: string[], preferred: string, fallback?: string,
): string {
  if (compatible.includes(preferred)) return preferred;
  const source = actionModelSources(options).find(item => item.variants.some(option => option.id === preferred));
  const connection = source?.connections.find(item => item.variants.some(option => option.id === preferred));
  const equivalent = connection?.variants.find(option => compatible.includes(option.id));
  if (equivalent) return equivalent.id;
  const candidates = source
    ? compatible.filter(id => source.variants.some(option => option.id === id))
    : compatible;
  if (fallback && candidates.includes(fallback)) return fallback;
  return candidates[0] ?? '';
}
