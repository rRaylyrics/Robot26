import { describe, expect, it } from 'vitest';
import type { System0StatePayload } from '../src/api';
import { system0ExecutionId, system0ExecutionProfile } from '../src/system0Execution';

function fixture(): System0StatePayload {
  return { selected: 'desktop', selected_profile: { id: 'desktop', label: 'Desktop' },
    execution: 'sim-g', execution_profile: { id: 'sim-g', label: 'G', rtc_available: false },
    slave: { system0: 'sim-g' }, options: [{ id: 'desktop' }, { id: 'sim-g' }] } as System0StatePayload;
}

describe('actual execution source', () => {
  it('uses the selected slave for title and capability gates while retaining the settings anchor', () => {
    const value = fixture();
    expect(system0ExecutionId(value)).toBe('sim-g');
    expect(system0ExecutionProfile(value)?.label).toBe('G');
    expect(system0ExecutionProfile(value)?.rtc_available).toBe(false);
    expect(value.selected_profile.id).toBe('desktop');
  });
  it('never falls back to Desktop when the slave has explicitly been unbound', () => {
    const value = fixture(); value.execution = ''; value.execution_profile = null;
    expect(system0ExecutionId(value)).toBe('');
    expect(system0ExecutionProfile(value)).toBeNull();
    delete value.execution_profile; delete value.execution;
    value.slave!.system0 = null;
    expect(system0ExecutionProfile(value)).toBeNull();
  });
  it('can read an older server by slave identity, then uses the legacy profile only without role fields', () => {
    const value = fixture(); delete value.execution_profile;
    expect(system0ExecutionProfile(value)?.id).toBe('sim-g');
    delete value.execution; delete value.slave;
    expect(system0ExecutionId(value)).toBe('desktop');
    expect(system0ExecutionProfile(value)?.id).toBe('desktop');
  });
});
