import { expect, it } from 'vitest';
import { simulationCounterAtReceipt } from '../src/simulationRecordingClock';

it('shows measured world counters across waits and changing actual speed, without interpolating exposures', () => {
  const clock = {kind: 'simulation' as const, status: 'ready' as const,
    elapsed_s: 2.75, anchors: [[1000, 0], [2000, 250], [5000, 250], [6000, 750], [7000, 2750]] as [number, number][]};
  expect(simulationCounterAtReceipt(clock, 1500)).toBe(0);
  expect(simulationCounterAtReceipt(clock, 4000)).toBe(.25);
  expect(simulationCounterAtReceipt(clock, 6000)).toBe(.75);
  expect(simulationCounterAtReceipt(clock, 9000)).toBe(2.75);
  expect(simulationCounterAtReceipt({...clock, status: 'unavailable'}, 9000)).toBeNull();
  expect(simulationCounterAtReceipt(undefined, 9000)).toBeNull();
});
