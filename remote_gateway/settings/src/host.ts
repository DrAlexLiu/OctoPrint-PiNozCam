// The few pieces of OctoPrint's page the Remote Access settings use, typed
// narrowly. pinozcam.js passes the real ones (Knockout, jQuery, PNotify,
// qrcode-generator, window); the tests pass fakes.

export interface Subscription {
  dispose(): void;
}

export interface Observable<T> {
  (): T;
  (value: T): void;
  peek(): T;
  subscribe(callback: (value: T) => void): Subscription;
}

export interface Computed<T> {
  (): T;
  peek(): T;
}

export interface Ko {
  observable<T>(value: T): Observable<T>;
  pureComputed<T>(read: () => T): Computed<T>;
}

export interface AjaxOptions {
  url: string;
  type: "GET" | "POST";
  dataType: "json";
  contentType?: string;
  data?: string;
}

export interface XhrLike {
  status?: number;
  responseJSON?: unknown;
}

export interface Deferred {
  done(callback: (answer: unknown) => void): Deferred;
  fail(callback: (xhr: XhrLike) => void): Deferred;
}

export interface Element$ {
  hasClass(name: string): boolean;
  is(selector: string): boolean;
}

export interface JQueryLike {
  (selector: string): Element$;
  ajax(options: AjaxOptions): Deferred;
}

export interface QrCode {
  addData(text: string): void;
  make(): void;
  createSvgTag(options: { cellSize: number; margin: number }): string;
}

export type QrFactory = (typeNumber: number, level: string) => QrCode;

export interface ClipboardWindow {
  isSecureContext?: boolean;
  navigator?: { clipboard?: { writeText(text: string): Promise<void> } };
  crypto?: { getRandomValues(array: Uint8Array): Uint8Array };
  location?: { origin: string };
  addEventListener?(type: "focus", listener: () => void): void;
}

export interface DocumentLike {
  body?: { appendChild(node: unknown): unknown; removeChild(node: unknown): unknown } | null;
  createElement?(tag: "textarea"): {
    value: string;
    style: Record<string, string>;
    setAttribute(name: string, value: string): void;
    select(): void;
  };
  execCommand?(command: "copy"): boolean;
}

export type NotifyType = "success" | "error" | "info";

export interface Host {
  ko: Ko;
  $: JQueryLike;
  setTimeout(callback: () => void, ms: number): unknown;
  clearTimeout(handle: unknown): void;
  notify?: ((title: string, text: string, type: NotifyType) => void) | null;
  qrcode?: QrFactory | null;
  window?: ClipboardWindow | null;
  document?: DocumentLike | null;
}
