import type { TaskAssistSuggestion } from './taskCard';

/** The only modes the text helper needs to understand.  Agent input is a
 * single instruction and is normalized by the component before calling this. */
export type TaskAssistTextMode = 'single' | 'instruction-list';

function cleanText(value: unknown, limit = 200): string {
  return String(value ?? '').trim().slice(0, limit);
}

function splitPlanText(value: string): string[] {
  return value
    .split(/\r?\n|[。！？；;]+/)
    .map((part) => cleanText(part))
    .filter(Boolean)
    .slice(0, 20);
}

/**
 * Normalize a possibly richer/older /cards/assist response to the mode the
 * operator selected.  In particular, a late or mode-insensitive model response
 * must not silently switch a form between single and Plan.  The former
 * configuration recommendations are deliberately removed from the emitted
 * object; this helper is text-only by contract.
 */
export function normalizeTaskAssistSuggestion(
  out: TaskAssistSuggestion,
  mode: TaskAssistTextMode,
  brief = '',
): TaskAssistSuggestion {
  const textOnly = { ...out };
  delete textOnly.recommendations;

  if (mode === 'instruction-list') {
    // A few older models return one semicolon-delimited string inside `steps`.
    // Flatten those separators so Plan mode still presents atomic, reviewable
    // steps instead of a single paragraph.
    const steps = (Array.isArray(out.steps) ? out.steps : [])
      .flatMap((step) => splitPlanText(cleanText(step)))
      .slice(0, 20);
    const fallback = cleanText(out.instruction) || cleanText(out.task) || brief.trim();
    return {
      ...textOnly,
      mode,
      instruction: '',
      detail: '',
      steps: steps.length ? steps : splitPlanText(fallback),
    };
  }

  const instruction = cleanText(out.instruction)
    || cleanText(out.task)
    || (Array.isArray(out.steps)
      ? out.steps.map((step) => cleanText(step)).filter(Boolean).join('；')
      : '')
    || brief.trim();
  return {
    ...textOnly,
    mode: 'single',
    instruction: cleanText(instruction),
    steps: [],
  };
}
