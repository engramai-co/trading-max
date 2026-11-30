"use client";

import { Toast as ToastPrimitive } from "@base-ui/react/toast";
import { useLocale } from "@/components/locale-provider";
import { CloseButton } from "./button";

const toastRootClass = [
  "pointer-events-auto overflow-auto rounded-(--radius-popover) border border-panel-edge bg-popover text-popover-foreground shadow-(--shadow-popover)",
  "[transform:translate(var(--toast-swipe-movement-x,0px),var(--toast-swipe-movement-y,0px))] [transition:opacity_var(--motion-base)] motion-reduce:[transition:opacity_var(--motion-exit)]",
  "focus-visible:[outline:2px_solid_var(--ring)] focus-visible:outline-offset-2 data-starting-style:opacity-0 data-ending-style:opacity-0 data-limited:hidden",
].join(" ");

const toastViewportClass = [
  "pointer-events-none fixed z-(--z-toast) grid gap-[12px] w-[min(384px,calc(100%-32px))] max-h-[calc(100%-32px)]",
  "[inset:max(16px,env(safe-area-inset-top))_max(16px,env(safe-area-inset-right))_auto_auto]",
].join(" ");

function ToastList() {
  const { locale } = useLocale();
  const { toasts } = ToastPrimitive.useToastManager();
  return toasts.map((toast) => (
    <ToastPrimitive.Root toast={toast} key={toast.id} data-slot="toast" className={toastRootClass} swipeDirection={["up", "right"]}>
      <ToastPrimitive.Content className="flex items-start gap-3 p-4">
        <div className="min-w-0 flex-1 [overflow-wrap:anywhere]">
          <ToastPrimitive.Title className="text-sm font-semibold" />
          <ToastPrimitive.Description className="text-sm text-muted-foreground" />
        </div>
        <ToastPrimitive.Close
          render={<CloseButton aria-label={locale === "zh" ? "关闭通知" : "Dismiss notification"} />}
        />
      </ToastPrimitive.Content>
    </ToastPrimitive.Root>
  ));
}

/** Optional feedback for user actions. Workspace status and recovery belong beside the affected content. */
export function Toaster({ children }: { children: React.ReactNode }) {
  const { locale } = useLocale();
  return (
    <ToastPrimitive.Provider timeout={0}>
      {children}
      <ToastPrimitive.Portal>
        <ToastPrimitive.Viewport data-slot="toast-viewport" className={toastViewportClass} aria-label={locale === "zh" ? "通知" : "Notifications"}>
          <ToastList />
        </ToastPrimitive.Viewport>
      </ToastPrimitive.Portal>
    </ToastPrimitive.Provider>
  );
}

export const useToastManager = ToastPrimitive.useToastManager;
