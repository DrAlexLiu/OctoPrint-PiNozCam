// The Worker's bindings: the Durable Object namespace, the marker the plugin
// reads through the management API, and one secret per installation. There is no global password, board key or user name.
import type { Gateway } from "./gateway.ts";

export interface Env {
  GATEWAY: DurableObjectNamespace<Gateway>;
  // {"app":"pinozcam-gateway","build":n,"protocol":2,"version":"..."}; not read by the Worker.
  PINOZCAM_GATEWAY?: string;
  // PZI_<install id>: one installation record each (records.ts, registry.ts).
  [binding: `PZI_${string}`]: string | undefined;
}

// The Durable Object that holds the removal freeze. An underscore is never
// part of a printer name, so it cannot collide.
export const CONTROL = "__control";
// The object of an installation, whatever name its printer has: its newest
// login, its passkeys (passkeystore.ts) and its push key (push.ts).
export const installationStub = (env: Env, install: string) =>
  env.GATEWAY.get(env.GATEWAY.idFromName("__install." + install));
