import type { PluginWorkspacePanelProps } from "@getpaseo/plugin/client";
import { useRpc } from "@getpaseo/plugin/client";
import { ScrollView, useToast } from "@getpaseo/plugin/client/react-native";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useMemo, useState } from "react";
import { Pressable, Text, View } from "react-native";
import {
  COMMAND_IDS,
  fetchUsageRpc,
  type ClineUsage,
  GUARDS,
  guardRpc,
  runCommandRpc,
  WINDOWS,
  type RunResult,
} from "../shared/ops";

type CommandId = (typeof COMMAND_IDS)[number];
type Guard = (typeof GUARDS)[number];
type Window = (typeof WINDOWS)[number];

const REPO_ACTIONS: readonly { id: CommandId; label: string }[] = [
  { id: "git-status", label: "Status" },
  { id: "git-fetch", label: "Fetch" },
  { id: "git-pull", label: "Pull" },
  { id: "git-push", label: "Push" },
  { id: "preview-my-apps", label: "Preview my-apps" },
  { id: "preview-infra-apps", label: "Preview infra-apps" },
];

const GUARD_LABELS: Record<Guard, string> = {
  "git-push": "git push",
  "pulumi-up": "pulumi up / destroy",
  pyinfra: "pyinfra",
  "kubectl-edit": "kubectl edit",
};

/** Percent for a Cline window; a dash when Cline did not report that window. */
function percentLabel(value: number | null): string {
  return value == null ? "—" : `${Math.round(value)}%`;
}

/** One line for all three windows, e.g. `5h 6% · week 6% · month 35%`. */
function usageLine(usage: ClineUsage): string {
  return [
    `5h ${percentLabel(usage.five_hour_percent)}`,
    `week ${percentLabel(usage.weekly_percent)}`,
    `month ${percentLabel(usage.monthly_percent)}`,
  ].join(" · ");
}

export function OpsPanel({ theme, layout, workspaceId }: PluginWorkspacePanelProps) {
  const runCommand = useRpc(runCommandRpc);
  const runGuard = useRpc(guardRpc);
  const fetchUsage = useRpc(fetchUsageRpc);
  const toast = useToast();

  const [result, setResult] = useState<RunResult | null>(null);

  const onError = (error: unknown) => {
    toast.error(error instanceof Error ? error.message : String(error));
  };

  const command = useMutation<RunResult, Error, CommandId>({
    mutationFn: (id) => runCommand({ workspaceId, id }),
    onSuccess: setResult,
    onError,
  });
  const guard = useMutation<
    RunResult,
    Error,
    { action: "list" | "clear" | "approve"; guard?: Guard; window?: Window }
  >({
    mutationFn: (input) =>
      runGuard({
        workspaceId,
        action: input.action,
        guard: input.guard,
        window: input.window ?? "once",
      }),
    onSuccess: setResult,
    onError,
  });

  const { data: usage } = useQuery<ClineUsage | null>({
    queryKey: ["usage", workspaceId],
    queryFn: () => fetchUsage({ workspaceId }),
    staleTime: 60_000,
  });

  const styles = useMemo(
    () => ({
      screen: { flex: 1, backgroundColor: theme.colors.surface0 },
      content: { padding: layout.compact ? 12 : 16, gap: 16 },
      section: { gap: 8 },
      heading: {
        color: theme.colors.foregroundMuted,
        fontSize: 12,
        letterSpacing: 1,
        textTransform: "uppercase" as const,
      },
      row: { flexDirection: "row" as const, flexWrap: "wrap" as const, gap: 8 },
      button: {
        paddingVertical: 8,
        paddingHorizontal: 12,
        borderRadius: 8,
        borderWidth: 1,
        borderColor: theme.colors.border,
        backgroundColor: theme.colors.surface2,
      },
      buttonText: { color: theme.colors.foreground, fontSize: 13 },
      usage: { color: theme.colors.foreground, fontSize: 18 },
      status: { color: theme.colors.foregroundMuted, fontSize: 12 },
      output: {
        padding: 10,
        borderRadius: 8,
        borderWidth: 1,
        borderColor: theme.colors.border,
        backgroundColor: theme.colors.surface1,
      },
      outputText: {
        color: theme.colors.foreground,
        fontFamily: "monospace" as const,
        fontSize: 12,
      },
    }),
    [theme, layout.compact],
  );

  const busy = command.isPending || guard.isPending;

  const statusText = busy
    ? "Running..."
    : result
      ? `$ ${result.command}${result.exitCode !== null ? ` (exit ${result.exitCode})` : ""}`
      : "Ready";

  const usageText = usage ? usageLine(usage) : "unavailable";

  return (
    <ScrollView style={styles.screen} contentContainerStyle={styles.content}>
      <View style={styles.section}>
        <Text style={styles.heading}>Cline usage</Text>
        <Text style={styles.usage}>{usageText}</Text>
      </View>

      <View style={styles.section}>
        <Text style={styles.heading}>Guard approvals</Text>
        <View style={styles.row}>
          {GUARDS.map((guardId) => (
            <Pressable
              key={guardId}
              accessibilityRole="button"
              disabled={busy}
              style={styles.button}
              onPress={() => guard.mutate({ action: "approve", guard: guardId, window: "once" })}
            >
              <Text style={styles.buttonText}>{GUARD_LABELS[guardId]} once</Text>
            </Pressable>
          ))}
        </View>
        <View style={styles.row}>
          {GUARDS.map((guardId) => (
            <Pressable
              key={`${guardId}-10m`}
              accessibilityRole="button"
              disabled={busy}
              style={styles.button}
              onPress={() => guard.mutate({ action: "approve", guard: guardId, window: "10m" })}
            >
              <Text style={styles.buttonText}>{GUARD_LABELS[guardId]} 10m</Text>
            </Pressable>
          ))}
        </View>
        <View style={styles.row}>
          <Pressable
            accessibilityRole="button"
            disabled={busy}
            style={styles.button}
            onPress={() => guard.mutate({ action: "list" })}
          >
            <Text style={styles.buttonText}>List grants</Text>
          </Pressable>
          <Pressable
            accessibilityRole="button"
            disabled={busy}
            style={styles.button}
            onPress={() => guard.mutate({ action: "clear" })}
          >
            <Text style={styles.buttonText}>Clear grants</Text>
          </Pressable>
        </View>
      </View>

      <View style={styles.section}>
        <Text style={styles.heading}>Repo</Text>
        <View style={styles.row}>
          {REPO_ACTIONS.map((action) => (
            <Pressable
              key={action.id}
              accessibilityRole="button"
              disabled={busy}
              style={styles.button}
              onPress={() => command.mutate(action.id)}
            >
              <Text style={styles.buttonText}>{action.label}</Text>
            </Pressable>
          ))}
        </View>
      </View>

      <View style={styles.section}>
        <Text style={styles.status}>{statusText}</Text>
        <View style={styles.output}>
          <Text style={styles.outputText} selectable>
            {result?.output || "(no output)"}
          </Text>
        </View>
      </View>
    </ScrollView>
  );
}
