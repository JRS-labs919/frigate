import { cn } from "@/lib/utils";

// Decorative HUD linework from the design system: concentric orbit arcs (login
// and empty states) and 45 degree circuit traces. Always aria-hidden, colored
// by token variables through currentColor.

type DecorProps = {
  className?: string;
};

export function HudOrbit({ className }: DecorProps) {
  return (
    <svg
      viewBox="0 0 900 900"
      className={cn("hud-orbit", className)}
      aria-hidden="true"
      focusable="false"
      fill="none"
      stroke="currentColor"
    >
      <circle cx="450" cy="450" r="440" strokeWidth="1" />
      <circle
        cx="450"
        cy="450"
        r="400"
        strokeWidth="10"
        strokeDasharray="1 9"
      />
      <circle cx="450" cy="450" r="340" strokeWidth="1" />
      <circle className="hot" cx="450" cy="450" r="280" strokeWidth="1" />
      <circle cx="450" cy="450" r="220" strokeWidth="1" strokeDasharray="4 6" />
      <circle cx="450" cy="450" r="130" strokeWidth="1" />
      <path
        className="act"
        d="M450 110 A340 340 0 0 1 742 278"
        strokeWidth="3"
      />
      <path
        className="hot"
        d="M130 450 A320 320 0 0 1 220 226"
        strokeWidth="2"
      />
      <g className="act" fill="currentColor" stroke="none">
        <circle cx="610" cy="290" r="5" />
        <circle cx="560" cy="340" r="4" />
      </g>
      <path className="hot" d="M450 450 L700 200" strokeWidth="1" />
      <circle className="hot" cx="520" cy="380" r="16" strokeWidth="1" />
      <circle className="hot" cx="490" cy="410" r="8" strokeWidth="1" />
    </svg>
  );
}

export function HudCircuit({ className }: DecorProps) {
  return (
    <svg
      viewBox="0 0 560 260"
      className={cn("hud-trace", className)}
      aria-hidden="true"
      focusable="false"
    >
      <path d="M0 40 H40 L80 80 H260 L300 40 H560" />
      <path d="M140 0 V20 L170 50 H420" />
      <path d="M560 140 H460 L420 180 V240" />
      <path d="M500 0 V60 L520 80 V120" />
      <rect className="cap" x="256" y="76" width="8" height="8" />
      <rect className="cap" x="416" y="236" width="8" height="8" />
      <rect className="cap" x="516" y="116" width="8" height="8" />
    </svg>
  );
}

type EmptyIconProps = {
  children: React.ReactNode;
};

/** Empty state icon framed by four corner brackets, with the faint orbit
 * behind it; place inside a `relative isolate` container. */
export function HudEmptyIcon({ children }: EmptyIconProps) {
  return (
    <>
      <HudOrbit className="hud-empty__orbit pointer-events-none max-w-[90vw]" />
      <div className="hud-empty__icon [&>svg]:!size-10">
        <span className="hud-brackets hud-brackets--all" aria-hidden="true" />
        {children}
      </div>
    </>
  );
}
