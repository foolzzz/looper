import { useEffect, useState } from "react";
import { LogOut } from "lucide-react";
import { fetchStatus } from "@/lib/api";
import { useLocale } from "@/lib/i18n";
import { cn } from "@/lib/utils";

/** Ends this browser's session. A plain form POST, so the browser sends the page's Origin and follows the redirect to
 * /login. Shown only when the server says the browser holds a session. */
export function SignOut({ collapsed = false }: { collapsed?: boolean } = {}) {
  const { tx } = useLocale();
  const [can, setCan] = useState(false);

  useEffect(() => {
    fetchStatus()
      .then((s) => setCan(s.can_sign_out === true))
      .catch(() => setCan(false));
  }, []);

  if (!can) return null;
  const label = tx("退出登录", "Sign out");
  return (
    <form method="post" action="/logout">
      <button
        type="submit"
        title={collapsed ? label : undefined}
        aria-label={collapsed ? label : undefined}
        className={cn(
          "flex min-h-11 w-full items-center gap-3 rounded-md px-3 py-2 text-sm font-medium text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring",
          collapsed && "lg:justify-center lg:px-0",
        )}
      >
        <LogOut className="h-4 w-4 shrink-0" aria-hidden="true" />
        {collapsed ? <span className="lg:hidden">{label}</span> : label}
      </button>
    </form>
  );
}
