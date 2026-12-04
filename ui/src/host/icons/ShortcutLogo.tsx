import { BrandGlyph } from './BrandGlyph'
import shortcutLogoUrl from './shortcut-logo.svg'

/** A neutral Shortcut mark (not the official logo), rendered through the shared `BrandGlyph`.
 *
 * `BrandGlyph` owns the theme-aware CSS mask (including the quoting that keeps a
 * Vite-inlined `data:` URI from breaking the `url(...)` token), so this component
 * does not restate that styling. It only wraps the glyph in a span carrying
 * `data-provider-mark`, which is how the provider badge identifies which mark
 * rendered and which `BrandGlyph` itself does not expose.
 */
export default function ShortcutLogo({ size = 13, className = '' }: { size?: number; className?: string }) {
  return (
    <span aria-hidden="true" className="inline-flex shrink-0" data-provider-mark="shortcut">
      <BrandGlyph url={shortcutLogoUrl} size={size} className={`inline-block ${className}`} />
    </span>
  )
}
