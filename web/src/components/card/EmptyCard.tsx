import React from "react";
import { Button } from "../ui/button";
import Heading from "../ui/heading";
import { Link } from "react-router-dom";
import { cn } from "@/lib/utils";
import { HudOrbit } from "@/components/hud/HudDecor";

type EmptyCardProps = {
  className?: string;
  icon: React.ReactNode;
  title: string;
  titleHeading?: boolean;
  description?: string;
  buttonText?: string;
  link?: string;
  onClick?: () => void;
};
export function EmptyCard({
  className,
  icon,
  title,
  titleHeading = true,
  description,
  buttonText,
  link,
  onClick,
}: EmptyCardProps) {
  let TitleComponent;

  if (titleHeading) {
    TitleComponent = (
      <Heading as="h4" className="hud-empty__title text-center">
        {title}
      </Heading>
    );
  } else {
    TitleComponent = (
      <div className="hud-empty__title text-center">{title}</div>
    );
  }

  return (
    // HUD empty state (B27): faint orbit behind, bracketed icon, display title
    <div
      className={cn(
        "relative isolate flex flex-col items-center gap-3",
        className,
      )}
    >
      <HudOrbit className="hud-empty__orbit pointer-events-none max-w-[90vw]" />
      <div className="hud-empty__icon [&>svg]:!size-10">
        <span className="hud-brackets hud-brackets--all" aria-hidden="true" />
        {icon}
      </div>
      {TitleComponent}
      {description && (
        <div className="mb-2 max-w-[440px] text-center text-muted-foreground">
          {description}
        </div>
      )}
      {buttonText?.length &&
        (onClick ? (
          <Button variant="outline" onClick={onClick}>
            {buttonText}
          </Button>
        ) : (
          <Button variant="outline">
            <Link to={link ?? "#"}>{buttonText}</Link>
          </Button>
        ))}
    </div>
  );
}
