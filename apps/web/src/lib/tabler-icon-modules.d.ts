/** Tabler ships one `.mjs` per icon without per-file typings; each default export is the shared `Icon` component type. */
declare module "@tabler/icons-react/dist/esm/icons/*.mjs" {
  import type { Icon } from "@tabler/icons-react"
  const component: Icon
  export default component
}
