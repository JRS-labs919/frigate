import { cn } from "@/lib/utils";

// App backdrop: blue frame corners, tinted panels, orbit rings and circuit
// linework behind every page. Four pieces, each pinned to its own corner so
// the composition holds at any aspect ratio. Decorative only: aria-hidden,
// no pointer events, colored by the HUD token variables (see hud.css).

type HudBackdropProps = {
  className?: string;
};

const SPARK =
  "M0 -11C1 -3 3 -1 11 0C3 1 1 3 0 11C-1 3 -3 1 -11 0C-3 -1 -1 -3 0 -11Z";

function Plus({ x, y, size = 9 }: { x: number; y: number; size?: number }) {
  return (
    <path
      className="bd-ink"
      d={`M${x - size} ${y}H${x + size}M${x} ${y - size}V${y + size}`}
    />
  );
}

function Spark({ x, y, scale = 1 }: { x: number; y: number; scale?: number }) {
  return (
    <path
      className="bd-ink-fill"
      d={SPARK}
      transform={`translate(${x} ${y}) scale(${scale})`}
    />
  );
}

// thin selection box with square handles, as on a design canvas
function Marquee({
  x,
  y,
  w,
  h,
}: {
  x: number;
  y: number;
  w: number;
  h: number;
}) {
  const handles = [
    [x, y],
    [x + w, y],
    [x, y + h],
    [x + w, y + h],
  ];
  return (
    <g>
      <rect className="bd-act" x={x} y={y} width={w} height={h} />
      {handles.map(([hx, hy]) => (
        <rect
          key={`${hx}-${hy}`}
          className="bd-solid"
          x={hx - 3}
          y={hy - 3}
          width="6"
          height="6"
        />
      ))}
    </g>
  );
}

export function HudBackdrop({ className }: HudBackdropProps) {
  return (
    <div className={cn("hud-bd", className)} aria-hidden="true">
      {/* bottom left: orbit rings, mostly off screen */}
      <svg
        className="hud-bd__orbit"
        viewBox="0 0 900 900"
        focusable="false"
        fill="none"
      >
        <circle className="bd-tint-2" cx="450" cy="450" r="440" />
        <circle className="bd-tint-2" cx="450" cy="450" r="230" />
        <circle className="bd-line" cx="450" cy="450" r="440" />
        <circle className="bd-ticks" cx="450" cy="450" r="402" />
        <circle className="bd-line" cx="450" cy="450" r="350" />
        <circle className="bd-act bd-faint" cx="450" cy="450" r="300" />
        <circle className="bd-line bd-dash" cx="450" cy="450" r="230" />
        <circle className="bd-line" cx="450" cy="450" r="140" />
        <path className="bd-arc" d="M450 100A350 350 0 0 1 753 275" />
        <path
          className="bd-arc bd-arc--thin"
          d="M240 210A318 318 0 0 1 400 136"
        />
        <path className="bd-act" d="M450 450L770 130" />
        <path className="bd-act bd-faint" d="M450 450L640 560" />
        <g className="bd-solid">
          <circle cx="770" cy="130" r="9" />
          <circle cx="662" cy="238" r="5" />
          <circle cx="580" cy="320" r="4" />
          <circle cx="640" cy="560" r="4" />
        </g>
        <g className="bd-bubble">
          <circle cx="500" cy="400" r="34" />
          <circle cx="452" cy="452" r="22" />
          <circle cx="536" cy="452" r="14" />
          <circle cx="410" cy="500" r="26" />
          <circle cx="474" cy="512" r="10" />
        </g>
        <Spark x={300} y={300} />
        <Plus x={610} y={410} />
      </svg>

      {/* top right: tinted panel, large arc, circuit traces */}
      <svg
        className="hud-bd__tr"
        viewBox="0 0 640 440"
        focusable="false"
        fill="none"
      >
        <circle className="bd-tint-2" cx="720" cy="250" r="270" />
        <polygon
          className="bd-tint"
          points="150,0 640,0 640,196 566,196 450,80 230,80"
        />
        <circle className="bd-arc bd-arc--thin" cx="720" cy="250" r="300" />
        <g className="bd-wide">
          <path className="bd-trace" d="M96 124H300L350 174H470" />
          <rect className="bd-solid" x="466" y="168" width="12" height="12" />
          <path className="bd-trace" d="M330 262H420L470 312H640" />
          <Plus x={300} y={236} />
          <Spark x={404} y={226} scale={0.9} />
        </g>
        <g className="bd-dot">
          {[0, 1, 2, 3].map((col) =>
            [0, 1, 2].map((row) => (
              <circle
                key={`${col}-${row}`}
                cx={500 + col * 16 + row * 8}
                cy={226 + row * 14}
                r="2"
              />
            )),
          )}
        </g>
      </svg>

      {/* top left: chamfered frame corner */}
      <svg
        className="hud-bd__tl"
        viewBox="0 0 600 500"
        focusable="false"
        fill="none"
      >
        <polygon
          className="bd-solid"
          points="0,0 350,0 332,12 66,12 18,60 18,340 0,358"
        />
        <rect className="bd-solid" x="392" y="0" width="52" height="12" />
        <rect className="bd-solid" x="456" y="0" width="52" height="12" />
        <g className="bd-wide">
          <path className="bd-trace" d="M36 318V156L96 96H250" />
          <path className="bd-trace" d="M0 430H70L104 464H180" />
          <Plus x={290} y={150} />
          <Spark x={76} y={388} scale={0.8} />
        </g>
      </svg>

      {/* bottom right: frame corner, bar and marks */}
      <svg
        className="hud-bd__br"
        viewBox="0 0 640 420"
        focusable="false"
        fill="none"
      >
        <polygon
          className="bd-solid"
          points="0,420 30,390 566,390 614,342 614,104 640,78 640,420"
        />
        <path className="bd-trace" d="M96 366H300L332 334H470" />
        <rect className="bd-ink-fill" x="344" y="352" width="200" height="7" />
        <path className="bd-trace" d="M448 250H536L556 270H596" />
        <path className="bd-trace" d="M478 262H530" />
        <g className="bd-ink-fill">
          <rect x="520" y="296" width="9" height="9" />
          <rect x="532" y="296" width="9" height="9" />
          <rect x="556" y="296" width="9" height="9" />
          <rect x="532" y="308" width="9" height="9" />
          <rect x="544" y="308" width="9" height="9" />
          <rect x="520" y="320" width="9" height="9" />
          <rect x="556" y="320" width="9" height="9" />
          <rect x="568" y="308" width="9" height="9" />
        </g>
        <Marquee x={150} y={236} w={190} h={72} />
        <Plus x={352} y={226} />
        <Spark x={112} y={300} />
      </svg>
    </div>
  );
}
