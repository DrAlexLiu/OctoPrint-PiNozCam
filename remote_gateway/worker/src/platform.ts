// Where a printer is in its gateway's address. Since 1.1.2rc7 each one has a
// gateway of its own and is at the root of it: its record says so (`root`,
// records.ts), and the printer's name is that of the gateway. A gateway of
// before can have many printers, each below /<printer>/.
export interface At {
  printer: string;
  root?: boolean;
}

// In front of the printer's own paths. Never client input.
export const prefixOf = (at: At): string => at.root ? "" : "/" + at.printer;
export const homeOf = (at: At): string => prefixOf(at) + "/";
