import { LoaderCircle } from "lucide-react";

import { cn } from "@/lib/utils";

/**
 * "Continue with Google" button following Google's Sign in with Google
 * branding guidelines (Light theme, rectangular):
 * https://developers.google.com/identity/branding-guidelines
 *
 * The logo is Google's official "G" from their signin-assets bundle
 * (public/brand/google-g.png). Do not recolor, stretch or replace it, and do
 * not show it without the text. Hover/pressed use Material 3 state layers,
 * which Google's guidelines leave unspecified.
 */
const base = (import.meta.env.BASE_URL ?? "/") as string;
const LOGO_SRC = `${base.endsWith("/") ? base : `${base}/`}brand/google-g.png`;
// Set inline: an arbitrary Tailwind font-[…] class with these quoted names did
// not set font-family. admin.astro and invite.astro load Google Sans 500.
const FONT_STYLE = { fontFamily: '"Google Sans", Roboto, Arial, sans-serif' };

export function GoogleSignInButton({
  onClick,
  disabled = false,
  busy = false,
  className,
}: {
  onClick: () => void;
  disabled?: boolean;
  busy?: boolean;
  className?: string;
}) {
  const inactive = disabled || busy;
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={inactive}
      aria-busy={busy || undefined}
      style={FONT_STYLE}
      className={cn(
        "group relative flex h-10 w-full items-center justify-center overflow-hidden rounded-[4px] border border-[#747775] bg-white px-[42px] text-[14px] font-medium leading-5 text-[#1F1F1F] transition-shadow",
        "hover:shadow-[0_1px_2px_rgba(60,64,67,0.30),0_1px_3px_1px_rgba(60,64,67,0.15)]",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background",
        "disabled:cursor-not-allowed disabled:border-[#1F1F1F]/12 disabled:hover:shadow-none",
        className,
      )}
    >
      <span
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 bg-[#303030] opacity-0 transition-opacity group-hover:opacity-[0.08] group-active:opacity-[0.12] group-disabled:opacity-0"
      />
      <img
        src={LOGO_SRC}
        alt=""
        aria-hidden="true"
        width={20}
        height={20}
        className={cn(
          "absolute left-3 top-1/2 size-5 -translate-y-1/2",
          disabled && !busy && "opacity-[0.38]",
        )}
      />
      <span className={cn("truncate", disabled && !busy && "opacity-[0.38]")}>
        Continue with Google
      </span>
      {busy ? (
        <LoaderCircle
          className="absolute right-3 top-1/2 size-4 -translate-y-1/2 animate-spin"
          aria-hidden="true"
          data-testid="google-signin-spinner"
        />
      ) : null}
    </button>
  );
}
