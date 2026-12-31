import type { PluginServerContext } from "@getpaseo/plugin/server";
import { fetchUsage, runCommand, runGuard } from "./server/ops";
import { fetchUsageRpc, guardRpc, runCommandRpc } from "./shared/ops";

export default function contribute(server: PluginServerContext) {
  server.handle(runCommandRpc, runCommand);
  server.handle(fetchUsageRpc, fetchUsage);
  server.handle(guardRpc, runGuard);
  return () => {};
}
