import { useState } from "react";
import { PictureInPicture2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useLocale } from "@/lib/i18n";
import { isPopoutWindow, openPopoutWindow } from "@/lib/popout";
import { cn } from "@/lib/utils";

export interface PopoutButtonProps {
  popoutKey: string;
  routeHash: string;
  title?: string;
  className?: string;
}

export function PopoutButton({
  popoutKey,
  routeHash,
  title,
  className,
}: PopoutButtonProps) {
  const { tx } = useLocale();
  const [opening, setOpening] = useState(false);

  if (isPopoutWindow()) {
    return null;
  }

  const label = tx("独立窗口打开", "Open in pop-out window");

  const handleClick = () => {
    if (opening) return;
    setOpening(true);
    void openPopoutWindow({ key: popoutKey, routeHash, title }).finally(() => {
      setOpening(false);
    });
  };

  return (
    <Button
      type="button"
      variant="ghost"
      size="sm"
      disabled={opening}
      aria-label={label}
      title={label}
      onClick={handleClick}
      className={cn(
        "h-7 w-7 shrink-0 p-0 text-muted-foreground hover:text-foreground",
        className,
      )}
    >
      <PictureInPicture2 className="h-3.5 w-3.5" aria-hidden="true" />
    </Button>
  );
}
