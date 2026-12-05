export type DockGroups<Panel extends string> = Partial<Record<Panel, Panel[]>>;

/** Each entry is flat. Its key owns placement and its members share the card body. */
export function groupOwner<Panel extends string>(groups: DockGroups<Panel>, panel: Panel): Panel | undefined {
  return (Object.keys(groups) as Panel[]).find(owner => groups[owner]?.includes(panel));
}

export function normalizeDockGroups<Panel extends string>(
  panels: Panel[], stored: DockGroups<Panel>,
): DockGroups<Panel> {
  const groups: DockGroups<Panel> = {};
  const claimed = new Set<Panel>();
  for (const owner of panels) {
    const children = stored[owner];
    if (claimed.has(owner) || !Array.isArray(children)) continue;
    const members = [...new Set(children)].filter(panel =>
      panels.includes(panel) && panel !== owner && !claimed.has(panel));
    if (!members.length) continue;
    groups[owner] = members;
    claimed.add(owner);
    for (const member of members) claimed.add(member);
  }
  return groups;
}

export function mergeDockGroups<Panel extends string>(
  groups: DockGroups<Panel>, source: Panel, destination: Panel,
): DockGroups<Panel> {
  const target = groupOwner(groups, destination) ?? destination;
  if (target === source || groupOwner(groups, source) === target || groups[source]?.includes(target)) return groups;
  const next = { ...groups };
  const previous = groupOwner(groups, source);
  if (previous) {
    const remaining = next[previous]!.filter(item => item !== source);
    if (remaining.length) next[previous] = remaining;
    else delete next[previous];
  }
  next[target] = [...(next[target] ?? []), source, ...(next[source] ?? [])];
  delete next[source];
  return next;
}
