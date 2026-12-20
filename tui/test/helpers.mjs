import {setTimeout as wait} from 'node:timers/promises';
import {stripTerminalSequences} from '@earendil-works/pi-tui';

/** A terminal that records output; `type` feeds keys, `screen` reads the last rendered frame. */
export class FakeTerminal {
  columns = 90; rows = 30; kittyProtocolActive = false;
  start(onInput, onResize) { this.onInput = onInput; this.onResize = onResize; }
  stop() {}
  async drainInput() {}
  write() {}
  moveBy() {} hideCursor() {} showCursor() {} clearLine() {} clearFromCursor() {} clearScreen() {}
  setTitle() {} setProgress() {} setProgramStatus() {}
  type(...keys) { for (const key of keys) this.onInput(key); }
  text(value) { for (const ch of value) this.onInput(ch); }
}

export function screen(tui) {
  return tui.getScreenLines().map(line => stripTerminalSequences(line).trimEnd()).join('\n');
}

export async function until(tui, check, label = String(check)) {
  for (let i = 0; i < 300; i++) {
    tui.renderNow?.();
    const text = screen(tui);
    if (typeof check === 'string' ? text.includes(check) : check(text)) return text;
    await wait(10);
  }
  throw new Error(`timed out waiting for ${label}; screen:\n${screen(tui)}`);
}

export const keys = {enter: '\r', escape: '\x1b', ctrlC: '\x03', ctrlO: '\x0f', right: '\x1b[C', left: '\x1b[D'};
