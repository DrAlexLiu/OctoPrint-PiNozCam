// The routing map of one deployed version: every PZI_<install id> binding
// parsed once per env object. A new version (a secret written, a new upload)
// brings a new env and so a new map; nothing here outlives the version it was
// built from.
import { BINDING_PREFIX, parseRecord } from "./records.ts";
import type { ActiveRecord, InstallRecord } from "./records.ts";

export interface Registry {
  // Active records by printer name; more than one is a conflict.
  byPrinter: ReadonlyMap<string, readonly ActiveRecord[]>;
  // Every valid record (locked or active) by install id.
  byInstall: ReadonlyMap<string, InstallRecord>;
  // Active records of a printer at the root; more than one is a conflict.
  roots: readonly ActiveRecord[];
  invalidRecords: number;
}

const cache = new WeakMap<object, Registry>();

function build(env: object): Registry {
  const byPrinter = new Map<string, ActiveRecord[]>();
  const byInstall = new Map<string, InstallRecord>();
  const roots: ActiveRecord[] = [];
  let invalidRecords = 0;
  for (const [name, value] of Object.entries(env)) {
    if (!name.startsWith(BINDING_PREFIX)) continue;
    const parsed = typeof value === "string" ? parseRecord(name, value) : null;
    if (!parsed || !("record" in parsed)) {
      // Routes nothing and authenticates nothing; the probe counts it.
      invalidRecords++;
      continue;
    }
    const rec = parsed.record;
    byInstall.set(rec.install, rec);
    if (rec.state === "active") {
      const list = byPrinter.get(rec.printer) ?? [];
      list.push(rec);
      byPrinter.set(rec.printer, list);
      if (rec.root) roots.push(rec);
    }
  }
  return { byPrinter, byInstall, roots, invalidRecords };
}

export function registry(env: object): Registry {
  let reg = cache.get(env);
  if (!reg) {
    reg = build(env);
    cache.set(env, reg);
  }
  return reg;
}

// The printer's one active record; null when it has none or several.
export function soleRecord(reg: Registry, printer: string): ActiveRecord | null {
  const list = reg.byPrinter.get(printer);
  return list && list.length === 1 ? (list[0] as ActiveRecord) : null;
}
