import {
  backgroundAnsi, colorToRgb, foregroundAnsi, getTerminalColorMode, parseColor, rgbColor,
  type EditorTheme, type MarkdownTheme, type SelectListTheme,
} from '@earendil-works/pi-tui';

// Dark palette in OKHSL (equal saturation looks equally colorful across hues), modeled on Pi's dark theme.
// Converted to ANSI once: color conversion is not cached by pi-tui and these run on every render.
const palette = {
  text: 'okhsl(234 3% 89%)',
  muted: 'okhsl(229 6% 67%)',
  dim: 'okhsl(229 8% 56%)',
  accent: 'okhsl(165 55% 70%)',      // TraceCode mint
  border: 'okhsl(229 8% 45%)',
  borderActive: 'okhsl(165 45% 58%)',
  success: 'okhsl(159 59% 67%)',
  error: 'okhsl(20 72% 67%)',
  warning: 'okhsl(70 80% 72%)',
  violet: 'okhsl(295 50% 70%)',
  blue: 'okhsl(232 54% 70%)',
  userBg: 'okhsl(233 30% 22%)',
  toolPendingBg: 'okhsl(229 5% 21%)',
  toolSuccessBg: 'okhsl(158 40% 20%)',
  toolErrorBg: 'okhsl(19 45% 22%)',
  toolWaitingBg: 'okhsl(70 45% 20%)',
  outputBg: 'okhsl(264 10% 18%)',
  selectedBg: 'okhsl(233 41% 28%)',
  scrollTrack: 'okhsl(237 7% 30%)',
  scrollThumb: 'okhsl(232 7% 60%)',
  searchBg: 'okhsl(53 51% 26%)',
} as const;
export type ColorName = keyof typeof palette;

const mode = getTerminalColorMode();
const noColor = !!process.env.NO_COLOR;
const codes = Object.fromEntries(Object.entries(palette).map(([name, value]) => {
  const {r, g, b} = colorToRgb(parseColor(value));
  const color = rgbColor(r, g, b);
  return [name, {fg: foregroundAnsi(color, mode), bg: backgroundAnsi(color, mode)}];
})) as Record<ColorName, {fg: string; bg: string}>;

// Each line gets a full reset from the TUI, so only the closing codes of this span are needed.
export const fg = (name: ColorName) => (text: string) => noColor ? text : `${codes[name].fg}${text}\x1b[39m`;
export const bg = (name: ColorName) => (text: string) => noColor ? text : `${codes[name].bg}${text}\x1b[49m`;
export const bold = (text: string) => `\x1b[1m${text}\x1b[22m`;
export const italic = (text: string) => `\x1b[3m${text}\x1b[23m`;
export const underline = (text: string) => `\x1b[4m${text}\x1b[24m`;
export const inverse = (text: string) => `\x1b[7m${text}\x1b[27m`;
export const strike = (text: string) => `\x1b[9m${text}\x1b[29m`;

export const markdownTheme: MarkdownTheme = {
  heading: text => bold(fg('warning')(text)),
  link: fg('blue'),
  linkUrl: fg('muted'),
  code: fg('violet'),
  codeBlock: fg('success'),
  codeBlockBorder: fg('muted'),
  quote: fg('muted'),
  quoteBorder: fg('muted'),
  hr: fg('muted'),
  listBullet: fg('violet'),
  bold,
  italic,
  strikethrough: strike,
  underline,
};

export const selectListTheme: SelectListTheme = {
  selectedPrefix: fg('accent'),
  selectedText: text => bold(fg('accent')(text)),
  description: fg('muted'),
  scrollInfo: fg('dim'),
  noMatch: fg('dim'),
};

export const editorTheme = (active: boolean): EditorTheme => ({
  borderColor: fg(active ? 'borderActive' : 'border'),
  selectList: selectListTheme,
});
