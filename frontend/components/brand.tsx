/** CallPilot mark: three ink squares and one accent square, drawn as SVG so it stays crisp at any size. */
export function BrandMark({ size = 24 }: { size?: number }) {
  return <svg className="brand-mark" width={size} height={size} viewBox="0 0 24 24" aria-hidden="true">
    <rect x="1" y="1" width="10" height="10" fill="var(--text)" />
    <rect x="14" y="2" width="8" height="8" fill="none" stroke="var(--text)" strokeWidth="2" />
    <rect x="2" y="14" width="8" height="8" fill="none" stroke="var(--text)" strokeWidth="2" />
    <rect x="13" y="13" width="10" height="10" fill="var(--accent)" />
  </svg>;
}
