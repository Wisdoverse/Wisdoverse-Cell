"use client";

import { useRef } from "react";

export function useDialogFocusReturn() {
  const opener = useRef<HTMLElement | null>(null);

  return {
    onOpenAutoFocus() {
      const activeElement = document.activeElement;
      opener.current = activeElement instanceof HTMLElement ? activeElement : null;
    },
    onCloseAutoFocus(event: Event, restoreFocus = true) {
      event.preventDefault();
      const element = opener.current;
      opener.current = null;
      if (
        restoreFocus &&
        element?.isConnected &&
        !element.matches(":disabled") &&
        document.activeElement === document.body
      ) {
        element.focus({ preventScroll: true });
      }
    },
    clearOpener() {
      opener.current = null;
    },
  };
}
