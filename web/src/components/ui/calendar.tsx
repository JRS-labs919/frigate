import { ChevronLeft, ChevronRight } from "lucide-react";
import { DayPicker } from "react-day-picker";
import { cn } from "@/lib/utils";
import { buttonVariants } from "@/components/ui/button";
import { useDateLocale } from "@/hooks/use-date-locale";

export type CalendarProps = React.ComponentProps<typeof DayPicker>;

function Calendar({
  className,
  classNames,
  showOutsideDays = true,
  ...props
}: CalendarProps) {
  const locale = useDateLocale();

  return (
    <DayPicker
      locale={locale}
      navLayout={"around"}
      showOutsideDays={showOutsideDays}
      className={cn("p-3", className)}
      classNames={{
        months: "flex flex-col sm:flex-row space-y-4 sm:space-x-4 sm:space-y-0",
        month: "relative",
        month_caption: "flex justify-center pt-1 relative items-center",
        month_grid: "w-full border-collapse space-y-1 mt-4",
        caption_label:
          "font-mono text-sm font-semibold uppercase tracking-[0.14em]",
        nav: "flex items-center justify-between",
        button_previous: cn(
          buttonVariants({ variant: "outline" }),
          "h-7 w-7 absolute top-0 left-1 bg-transparent fill-primary p-0 opacity-50 hover:opacity-100 z-10",
        ),
        button_next: cn(
          buttonVariants({ variant: "outline" }),
          "h-7 w-7 absolute top-0 right-1 bg-transparent fill-primary p-0 opacity-50 hover:opacity-100 z-10",
        ),
        weeks: "w-full border-collapse",
        weekdays: "flex justify-center",
        weekday:
          "w-9 font-mono text-[10px] font-normal uppercase tracking-[0.08em] text-muted-foreground",
        week: "flex w-full mt-2 justify-center",
        day: "h-9 w-9 text-center font-mono text-sm p-0 relative aria-selected:opacity-100",
        day_button: cn(
          "inline-flex h-9 w-9 items-center justify-center rounded-sm p-0 font-mono font-normal tabular-nums text-muted-foreground transition-colors hover:bg-foreground/10 hover:text-foreground focus-within:relative focus-within:z-20",
          "focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-hud-focus",
        ),
        range_start:
          "day-range-start !bg-accent [&>button]:bg-selected [&>button]:text-selected-foreground [&>button]:hover:bg-selected [&>button]:hover:text-selected-foreground",
        range_end:
          "day-range-end !bg-accent [&>button]:bg-selected [&>button]:text-selected-foreground [&>button]:hover:bg-selected [&>button]:hover:text-selected-foreground",
        selected: cn(
          props.mode === "range"
            ? " [&>button]:hover:bg-selected [&>button]:hover:text-white focus:bg-selected focus:text-white  [&>button]:aria-selected:text-primary"
            : " [&>button]:bg-selected [&>button]:font-bold [&>button]:text-selected-foreground [&>button]:[clip-path:polygon(5px_0,100%_0,100%_100%,0_100%,0_5px)] [&>button:focus-visible]:[clip-path:none] [&>button]:hover:bg-selected [&>button]:hover:text-selected-foreground focus:bg-selected focus:text-selected-foreground",
        ),
        today:
          "font-bold text-hud-accent [&>button]:text-hud-accent before:pointer-events-none before:absolute before:left-1/2 before:top-[3px] before:z-30 before:h-0.5 before:w-3 before:-translate-x-1/2 before:bg-hud-accent",
        outside:
          "day-outside text-muted-foreground opacity-50 !aria-selected:bg-accent/50 !aria-selected:text-muted-foreground !aria-selected:opacity-30",
        disabled: "text-muted-foreground opacity-35 line-through",
        range_middle:
          "aria-selected:bg-accent aria-selected:text-accent-foreground",
        hidden: "invisible",
        ...classNames,
      }}
      components={{
        Chevron: ({ ...props }) =>
          props.orientation === "left" ? (
            <ChevronLeft {...props} className="h-4 w-4" />
          ) : (
            <ChevronRight {...props} className="h-4 w-4" />
          ),
      }}
      {...props}
    />
  );
}
Calendar.displayName = "Calendar";

export { Calendar };
