import * as React from "react";
import { Slot } from "@radix-ui/react-slot";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

// HUD buttons (B22): chamfered on two corners, painted on pseudo layers by
// .hf so the focus outline is never clipped. Variant mapping follows the
// design system: default -> secondary button, secondary -> primary action
// (mono caps on action blue), select -> action-subtle, plus destructive,
// outline, ghost and link.
const buttonVariants = cva(
  "hf hf--2 hud-btn inline-flex items-center justify-center gap-2 whitespace-nowrap text-sm font-medium focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-hud-focus disabled:pointer-events-none disabled:opacity-45",
  {
    variants: {
      variant: {
        default: "text-primary",
        select: "hud-btn--select",
        destructive: "hud-btn--destructive",
        outline: "hud-btn--outline",
        secondary: "hud-btn--primary text-xs",
        ghost: "hud-btn--ghost",
        link: "hud-btn--link h-auto underline-offset-4",
      },
      size: {
        default: "h-10 px-4 py-2",
        xs: "hud-btn--xs size-6",
        sm: "h-8 px-3 text-xs",
        lg: "h-12 px-6 text-base",
        icon: "h-10 w-10",
      },
    },
    defaultVariants: {
      variant: "default",
      size: "default",
    },
  },
);

export interface ButtonProps
  extends React.ButtonHTMLAttributes<HTMLButtonElement>,
    VariantProps<typeof buttonVariants> {
  asChild?: boolean;
}

const Button = React.forwardRef<HTMLButtonElement, ButtonProps>(
  ({ className, variant, size, asChild = false, ...props }, ref) => {
    const Comp = asChild ? Slot : "button";
    return (
      <Comp
        className={cn(buttonVariants({ variant, size, className }))}
        ref={ref}
        {...props}
      />
    );
  },
);
Button.displayName = "Button";

export { Button, buttonVariants };
