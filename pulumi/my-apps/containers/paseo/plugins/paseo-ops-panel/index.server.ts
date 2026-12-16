import type { PluginServerContext } from "@getpaseo/plugin/server";
import { fetchUsage, runCommand, runGuard, runRaw } from "./server/ops";
import { fetchUsageRpc, guardRpc, runCommandRpc, runRawRpc } from "./shared/ops";

export default function contribute(server: PluginServerContext) {
  server.handle(runCommandRpc, runCommand);
  server.handle(runRawRpc, runRaw);
  server.handle(fetchUsageRpc, fetchUsage);
  server.handle(guardRpc, runGuard);
  return () => {};
}
