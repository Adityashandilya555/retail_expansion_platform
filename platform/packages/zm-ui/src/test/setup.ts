// jsdom lacks APIs Mantine relies on; shared by every TS project that renders @zm/ui (see vitest configs).
import { notifications } from "@mantine/notifications";
import { cleanup, configure } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// a findBy waits 3 s, not 1: a form loads lazily (S3-55), which takes longer on a busy run
configure({ asyncUtilTimeout: 3000 });

afterEach(() => {
  cleanup();
  notifications.clean(); // the notifications store is global: don't leak toasts into the next test
});

const { getComputedStyle } = window;
window.getComputedStyle = (elt) => getComputedStyle(elt);
window.HTMLElement.prototype.scrollIntoView = () => {};

Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: vi.fn().mockImplementation((query: string) => ({
    matches: false,
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  })),
});

class ResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
window.ResizeObserver = ResizeObserver;

// React Flow reads its zoom from a CSS transform; jsdom has no matrices and no layout, so 1 is right
class Matrix {
  m22 = 1;
}
window.DOMMatrixReadOnly = Matrix as unknown as typeof DOMMatrixReadOnly;

// Textarea autosize listens for font loads.
Object.defineProperty(document, "fonts", { configurable: true, value: new EventTarget() });
