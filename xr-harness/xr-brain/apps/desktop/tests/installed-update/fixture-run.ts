import { createInstalledUpdateRun, type InstalledUpdateSource } from '../../scripts/installed-update-qualification.ts'

/**
 * Allocate an installed-update test run using a synthetic destination.
 * @param parent - temporary directory for the run.
 * @param versions - the two qualification versions.
 * @param source - synthetic source checkout metadata.
 * @returns a run that never targets a deployed artifact service.
 */
export function createInstalledUpdateFixtureRun(
  parent: string, versions: readonly [string, string], source: InstalledUpdateSource,
) {
  return createInstalledUpdateRun(parent, versions, source, {
    origin: 'https://updates.example.test', bucket: 'desktop-update-test-1234567890',
  })
}
