import * as React from "react";

import { cn } from "@/lib/utils";

export interface TextareaProps
  extends React.TextareaHTMLAttributes<HTMLTextAreaElement> {}

const Textarea = React.forwardRef<HTMLTextAreaElement, TextareaProps>(
  ({ className, ...props }, ref) => {
    return (
      <textarea
        className={cn(
          "hud-field flex min-h-[80px] w-full rounded-sm border border-input bg-background px-3 py-2 text-sm transition-colors placeholder:text-muted-foreground aria-[invalid=true]:border-destructive hover:border-muted-foreground focus-visible:border-selected focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-hud-focus aria-[invalid=true]:focus-visible:border-destructive disabled:cursor-not-allowed disabled:opacity-45",
          className,
        )}
        ref={ref}
        {...props}
      />
    );
  },
);
Textarea.displayName = "Textarea";

export { Textarea };
