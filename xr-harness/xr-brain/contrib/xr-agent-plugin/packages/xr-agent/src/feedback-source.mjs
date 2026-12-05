/** Includes older sessions whose periodic observations used the mail source. */
export function isExecutionFeedbackSource(source) {
  return source?.kind === 'xr-mail' || source?.kind === 'xr-observation';
}
