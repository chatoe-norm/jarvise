import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { MoreHorizontal } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

export type ActionMenuItem = {
  label: string;
  onSelect: () => void;
  disabled?: boolean;
  tone?: "danger" | "default";
};

export type MenuState = { open: boolean; index: number };

export type MenuEvent =
  | { type: "toggle" }
  | { type: "escape" }
  | { type: "outside" }
  | { type: "close" }
  | { type: "arrow"; dir: 1 | -1; count: number }
  | { type: "enter" };

export type MenuRect = { top: number; right: number; bottom: number; left: number };

const MARGIN = 8;

/** Closed menu ignores Enter, so a second Enter after a choice does not select again. */
export function reduceActionMenu(
  state: MenuState,
  event: MenuEvent,
): { state: MenuState; select?: number } {
  if (!state.open) {
    if (event.type === "toggle") return { state: { open: true, index: 0 } };
    return { state };
  }
  switch (event.type) {
    case "toggle":
    case "escape":
    case "outside":
    case "close":
      return { state: { open: false, index: state.index } };
    case "arrow": {
      if (event.count <= 0) return { state };
      const index = (state.index + event.dir + event.count) % event.count;
      return { state: { open: true, index } };
    }
    case "enter":
      return { state: { open: false, index: state.index }, select: state.index };
    default: {
      const _never: never = event;
      return { state: _never };
    }
  }
}

/** Align the menu to the button's right edge and keep it inside the viewport. */
export function menuPosition(
  button: MenuRect,
  menu: { width: number; height: number },
  viewport: { width: number; height: number },
): { top: number; left: number } {
  const maxLeft = Math.max(MARGIN, viewport.width - menu.width - MARGIN);
  const left = Math.min(Math.max(MARGIN, button.right - menu.width), maxLeft);
  let top = button.bottom + 4;
  if (top + menu.height > viewport.height - MARGIN) top = button.top - menu.height - 4;
  const maxTop = Math.max(MARGIN, viewport.height - menu.height - MARGIN);
  top = Math.min(Math.max(MARGIN, top), maxTop);
  return { top, left };
}

export function ActionMenu({ items, label = "การทำงาน" }: { items: ActionMenuItem[]; label?: string }) {
  const [state, setState] = useState<MenuState>({ open: false, index: 0 });
  const [box, setBox] = useState<{ top: number; left: number } | null>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  function apply(event: MenuEvent, index = state.index) {
    const next = reduceActionMenu({ ...state, index }, event);
    if (next.select != null) {
      const item = items[next.select];
      if (!item || item.disabled) return;
      item.onSelect();
    }
    const closing = state.open && !next.state.open;
    setState(next.state);
    if (closing) buttonRef.current?.focus();
  }

  function move(dir: 1 | -1) {
    if (!state.open || items.length === 0) return;
    let index = state.index;
    for (let step = 0; step < items.length; step += 1) {
      index = reduceActionMenu({ open: true, index }, { type: "arrow", dir, count: items.length }).state.index;
      if (!items[index]?.disabled) break;
    }
    setState({ open: true, index });
  }

  useLayoutEffect(() => {
    if (!state.open) return;
    function place() {
      const rect = buttonRef.current?.getBoundingClientRect();
      if (!rect) return;
      const width = menuRef.current?.offsetWidth || 192;
      const height = menuRef.current?.offsetHeight || Math.max(36, items.length * 36);
      setBox(
        menuPosition(rect, { width, height }, { width: window.innerWidth, height: window.innerHeight }),
      );
    }
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [state.open, items.length]);

  useEffect(() => {
    if (!state.open) return;
    menuRef.current?.querySelector<HTMLButtonElement>(`[data-index="${state.index}"]`)?.focus();
  }, [state.open, state.index]);

  const applyRef = useRef(apply);
  applyRef.current = apply;

  useEffect(() => {
    if (!state.open) return;
    function onPointer(event: PointerEvent) {
      const target = event.target;
      if (!(target instanceof Node)) return;
      if (menuRef.current?.contains(target) || buttonRef.current?.contains(target)) return;
      applyRef.current({ type: "outside" });
    }
    function onKey(event: KeyboardEvent) {
      if (event.key !== "Escape") return;
      event.preventDefault();
      applyRef.current({ type: "escape" });
    }
    document.addEventListener("pointerdown", onPointer);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("pointerdown", onPointer);
      document.removeEventListener("keydown", onKey);
    };
  }, [state.open]);

  const menu =
    state.open && typeof document !== "undefined"
      ? createPortal(
          <div
            ref={menuRef}
            role="menu"
            aria-label={label}
            className="fixed z-[60] min-w-[10rem] rounded-md border border-[var(--color-border)] bg-[var(--color-card)] p-1 shadow-lg"
            style={box ? { top: box.top, left: box.left } : { top: 0, left: -9999 }}
          >
            {items.map((item, index) => (
              <button
                key={item.label}
                type="button"
                role="menuitem"
                data-index={index}
                disabled={item.disabled}
                className={cn(
                  "flex w-full items-center rounded-md px-3 py-2 text-left text-sm hover:bg-[var(--color-sidebar)] disabled:opacity-50",
                  item.tone === "danger" ? "text-[var(--color-danger)]" : "text-[var(--color-foreground)]",
                  index === state.index && "bg-[var(--color-sidebar)]",
                )}
                onClick={() => apply({ type: "enter" }, index)}
                onKeyDown={(event) => {
                  if (event.key === "ArrowDown") {
                    event.preventDefault();
                    move(1);
                  } else if (event.key === "ArrowUp") {
                    event.preventDefault();
                    move(-1);
                  }
                }}
              >
                {item.label}
              </button>
            ))}
          </div>,
          document.body,
        )
      : null;

  return (
    <>
      <Button
        ref={buttonRef}
        type="button"
        variant="ghost"
        size="sm"
        aria-haspopup="menu"
        aria-expanded={state.open}
        aria-label={label}
        onClick={() => apply({ type: "toggle" })}
        onKeyDown={(event) => {
          if (!state.open) return;
          if (event.key === "ArrowDown") {
            event.preventDefault();
            move(1);
          } else if (event.key === "ArrowUp") {
            event.preventDefault();
            move(-1);
          }
        }}
      >
        <MoreHorizontal className="h-4 w-4" aria-hidden />
      </Button>
      {menu}
    </>
  );
}
