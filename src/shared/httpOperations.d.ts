export function lookupOperation(method: string, path: string): readonly [
  target: "workspace" | "gateway" | "local" | "rpc" | "protocol",
  action: "read" | "receipt" | "subscribe" | "write" | "dispatch",
  reread: boolean,
] | undefined;
