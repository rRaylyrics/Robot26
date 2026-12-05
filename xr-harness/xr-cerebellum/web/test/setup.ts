/* Vitest's Node runtime exposes a placeholder localStorage global that is
 * unavailable without --localstorage-file. The UI tests exercise the same
 * browser journal used by the console, so provide a per-worker in-memory store
 * when that placeholder is absent. */
import { Window } from 'happy-dom';

const browserWindow = new Window({ url: 'http://localhost/' });
if (typeof globalThis.localStorage === 'undefined') {
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    value: browserWindow.localStorage,
  });
}
if (typeof globalThis.Storage === 'undefined') {
  Object.defineProperty(globalThis, 'Storage', {
    configurable: true,
    value: browserWindow.Storage,
  });
}
