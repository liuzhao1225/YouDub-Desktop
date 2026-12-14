export type ThemeSource = 'system' | 'light' | 'dark'

/** Validate an untrusted renderer value before it is assigned to nativeTheme.themeSource. */
export function parseThemeSource(value: unknown): ThemeSource | null {
  return value === 'system' || value === 'light' || value === 'dark' ? value : null
}
