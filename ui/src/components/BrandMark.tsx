import { cn } from "@/lib/utils";

/**
 * Marca de Factory Studio: una F geometrica (trazos rellenos, no depende de la fuente) sobre
 * el color primario. Es la misma figura que ui/public/favicon.svg: si cambias una, cambia
 * la otra.
 */
export function BrandMark({
  size = 36,
  className,
  decorative = false,
}: {
  size?: number;
  className?: string;
  decorative?: boolean;
}) {
  return (
    <svg
      viewBox="0 0 32 32"
      width={size}
      height={size}
      className={cn("shrink-0", className)}
      role={decorative ? undefined : "img"}
      aria-label={decorative ? undefined : "Factory Studio"}
      aria-hidden={decorative || undefined}
    >
      <rect width="32" height="32" rx="8" fill="var(--primary)" />
      <path d="M10 7.5h12.5v4H14.5v3.25H21v4h-6.5V24.5H10z" fill="var(--primary-foreground)" />
      <rect x="18.5" y="20.5" width="4" height="4" rx="1" fill="var(--primary-foreground)" opacity="0.65" />
    </svg>
  );
}
