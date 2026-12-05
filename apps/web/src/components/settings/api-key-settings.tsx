"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowUpRight, Check, KeyRound, Loader2, Plus, ShieldCheck, Trash2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { SecretReveal, SettingsSection } from "@/components/settings/settings-section";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useApiKeyScopes, useApiKeys } from "@/hooks/queries";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { formatDate, parseApiDate } from "@/lib/format";
import type { ApiKey, ApiKeyScope, ApiKeyScopeDefinition } from "@/lib/types";
import { cn } from "@/lib/utils";

const FALLBACK_SCOPES: ApiKeyScopeDefinition[] = [
  { id: "research:read", label: "Read research", description: "Projects, run status, audit events, results and review records." },
  { id: "research:write", label: "Run research", description: "Create and control runs, answer gates and use grounded run chat." },
  { id: "library:read", label: "Read papers", description: "List acquisition records and download workspace PDFs." },
  { id: "library:write", label: "Add papers", description: "Upload, attach and acquire open-access PDFs without delete access." },
];
const EXPIRY_DAYS = [30, 90, 180, 365] as const;
const READ_PREREQUISITE: Partial<Record<ApiKeyScope, ApiKeyScope>> = {
  "research:write": "research:read",
  "library:write": "library:read",
};

function toggleScope(current: ApiKeyScope[], scope: ApiKeyScope, checked: boolean): ApiKeyScope[] {
  if (checked) {
    const prerequisite = READ_PREREQUISITE[scope];
    return [...new Set([...current, scope, ...(prerequisite ? [prerequisite] : [])])];
  }
  return current.filter((item) => item !== scope && READ_PREREQUISITE[item] !== scope);
}

function KeyRow({
  apiKey,
  isGerman,
  pending,
  onRevoke,
}: {
  apiKey: ApiKey;
  isGerman: boolean;
  pending: boolean;
  onRevoke: () => void;
}) {
  const language = isGerman ? "de" : "en";
  const expired = apiKey.expires_at !== null && parseApiDate(apiKey.expires_at).getTime() < Date.now();
  const details = [
    `${isGerman ? "Erstellt" : "Created"} ${formatDate(apiKey.created_at, language)}`,
    apiKey.last_used_at
      ? `${isGerman ? "zuletzt genutzt" : "last used"} ${formatDate(apiKey.last_used_at, language)}`
      : (isGerman ? "nie genutzt" : "never used"),
    ...(apiKey.expires_at
      ? [`${expired
        ? (isGerman ? "abgelaufen" : "expired")
        : (isGerman ? "läuft ab" : "expires")} ${formatDate(apiKey.expires_at, language)}`]
      : []),
  ].join(" · ");

  return (
    <div className="flex items-center gap-3 rounded-xl border border-border px-3.5 py-2.5">
      <KeyRound className="size-4 shrink-0 text-muted-foreground" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-[0.8125rem] font-medium">
          {apiKey.name}{" "}
          <span className="font-mono text-[0.6875rem] text-muted-foreground">{apiKey.prefix}…</span>
        </p>
        <p className="text-[0.71875rem] text-muted-foreground">{details}</p>
        <div className="mt-1.5 flex flex-wrap gap-1">
          {apiKey.scopes.map((scope) => (
            <Badge key={scope} variant="secondary" className="rounded-full font-mono text-[0.5625rem] font-normal">
              {scope}
            </Badge>
          ))}
        </div>
      </div>
      {apiKey.revoked ? (
        <Badge variant="secondary" className="rounded-full text-[0.625rem]">
          {isGerman ? "widerrufen" : "revoked"}
        </Badge>
      ) : (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          className="size-7 text-muted-foreground hover:text-destructive"
          aria-label={isGerman ? `${apiKey.name} (${apiKey.prefix}…) widerrufen` : `Revoke ${apiKey.name} (${apiKey.prefix}…)`}
          disabled={pending}
          onClick={onRevoke}
        >
          {pending ? <Loader2 className="size-3.5 animate-spin" /> : <Trash2 className="size-3.5" />}
        </Button>
      )}
    </div>
  );
}

/** `revocationOnly` keeps listing and revoking available where creating keys is not allowed. */
export default function ApiKeySettings({ revocationOnly = false }: { revocationOnly?: boolean }) {
  const { me } = useAuth();
  const isGerman = me?.language === "de";
  const queryClient = useQueryClient();
  const { data: keys, isLoading, isError } = useApiKeys();
  const { data: definitions } = useApiKeyScopes();
  const [name, setName] = useState("");
  const [scopes, setScopes] = useState<ApiKeyScope[]>(["research:read"]);
  const [expiresInDays, setExpiresInDays] = useState("90");
  const [revealed, setRevealed] = useState<string | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<{ id: number; name: string; prefix: string } | null>(null);

  const create = useMutation({
    mutationFn: () => api.createApiKey(name.trim(), scopes, Number(expiresInDays)),
    onSuccess: (result) => {
      setRevealed(result.api_key);
      setName("");
      setScopes(["research:read"]);
      setExpiresInDays("90");
      void queryClient.invalidateQueries({ queryKey: ["api-keys"] });
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "API key creation failed."),
  });
  const revoke = useMutation({
    mutationFn: (id: number) => api.revokeApiKey(id),
    onSuccess: (_result, keyId) => {
      setRevokeTarget((current) => current?.id === keyId ? null : current);
      toast.success(isGerman ? "API-Schlüssel widerrufen." : "API key revoked.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "API key revocation failed."),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ["api-keys"] }),
  });

  const scopeOptions = definitions?.length ? definitions : FALLBACK_SCOPES;
  const emptyNote = "rounded-xl border border-dashed border-border px-4 py-6 text-center text-[0.78125rem] text-muted-foreground";

  return (
    <div className="mx-auto max-w-3xl space-y-4">
      {revocationOnly ? null : (
        <div className="rounded-2xl border border-border bg-muted/25 p-4">
          <div className="flex items-start gap-3">
            <span className="flex size-8 shrink-0 items-center justify-center rounded-full bg-accent text-moss">
              <ShieldCheck className="size-4" />
            </span>
            <div className="min-w-0 space-y-1">
              <p className="text-[0.8125rem] font-medium">
                {isGerman ? "Automatisierung mit minimalen Rechten" : "Least-privilege automation"}
              </p>
              <p className="text-[0.75rem] leading-relaxed text-muted-foreground">
                {isGerman
                  ? "Schlüssel erreichen nur die Forschungs- und Paper-Endpunkte, die du auswählst. Konto, Team, Writer, Umfragen, Interviews, Data Hub, Visual Lab, Webhooks und Löschaktionen bleiben für sie gesperrt."
                  : "Keys can access only the research and paper endpoints you select. They never unlock account, team, Writer, Survey, Interview, Data Hub, Visual Lab, webhook or destructive delete actions."}
              </p>
              <a
                href="/docs"
                className="inline-flex items-center gap-1 text-[0.71875rem] font-medium text-moss hover:underline"
              >
                {isGerman ? "API-Referenz lesen" : "Read the API reference"} <ArrowUpRight className="size-3" />
              </a>
            </div>
          </div>
        </div>
      )}

      {revocationOnly ? null : (
        <SettingsSection
          title={isGerman ? "Neuer API-Schlüssel" : "New API key"}
          description={isGerman ? "Schlüssel werden nur einmal angezeigt. Vergib nur notwendige Rechte." : "Keys are shown once. Grant only the scopes the client needs."}
          icon={<Plus className="size-3.5" />}
        >
          <div className="space-y-3">
            <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_9rem]">
              <div className="space-y-1.5">
                <Label htmlFor="api-key-name">{isGerman ? "Schlüsselname" : "Key name"}</Label>
                <Input
                  id="api-key-name"
                  value={name}
                  maxLength={80}
                  placeholder={isGerman ? "z. B. thesis-pipeline" : "e.g. thesis-pipeline"}
                  className="h-9 rounded-xl"
                  onChange={(event) => setName(event.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="api-key-expiry">{isGerman ? "Gültigkeit" : "Expires"}</Label>
                <Select value={expiresInDays} onValueChange={setExpiresInDays}>
                  <SelectTrigger id="api-key-expiry" className="h-9 w-full rounded-xl"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {EXPIRY_DAYS.map((days) => (
                      <SelectItem key={days} value={String(days)}>
                        {isGerman ? `${days} Tage` : `${days} days`}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
            </div>

            <div className="space-y-1.5">
              <p id="api-key-permissions" className="text-sm font-medium">{isGerman ? "Rechte" : "Permissions"}</p>
              <div role="group" aria-labelledby="api-key-permissions" className="grid gap-2 sm:grid-cols-2">
                {scopeOptions.map((scope) => {
                  const selected = scopes.includes(scope.id);
                  return (
                    <button
                      key={scope.id}
                      type="button"
                      aria-pressed={selected}
                      onClick={() => setScopes((current) => toggleScope(current, scope.id, !selected))}
                      className={cn(
                        "flex min-h-20 items-start gap-3 rounded-xl border p-3 text-left transition-colors",
                        selected ? "border-moss/55 bg-accent/70" : "border-border bg-background hover:bg-muted/40",
                      )}
                    >
                      <span
                        className={cn(
                          "mt-0.5 flex size-4 shrink-0 items-center justify-center rounded-full border",
                          selected ? "border-moss bg-moss text-white" : "border-muted-foreground/40",
                        )}
                      >
                        {selected ? <Check className="size-2.5" /> : null}
                      </span>
                      <span className="min-w-0">
                        <span className="block text-[0.78125rem] font-medium">{scope.label}</span>
                        <span className="mt-0.5 block text-[0.6875rem] leading-relaxed text-muted-foreground">
                          {scope.description}
                        </span>
                        <code className="mt-1 block font-mono text-[0.625rem] text-moss">{scope.id}</code>
                      </span>
                    </button>
                  );
                })}
              </div>
              <p className="text-[0.6875rem] text-muted-foreground">
                {isGerman
                  ? "Schreibrechte schließen das passende Leserecht automatisch ein."
                  : "Write permissions automatically include their matching read permission."}
              </p>
            </div>

            <Button
              type="button"
              size="sm"
              className="h-9 w-full rounded-xl sm:w-auto"
              disabled={!name.trim() || scopes.length === 0 || create.isPending}
              onClick={() => create.mutate()}
            >
              {create.isPending ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}
              {isGerman ? "Eingeschränkten Schlüssel erstellen" : "Create restricted key"}
            </Button>
          </div>
        </SettingsSection>
      )}

      {revealed && !revocationOnly ? (
        <SecretReveal
          secret={revealed}
          note={isGerman ? "Kopiere den Schlüssel jetzt; er wird nicht erneut angezeigt." : "Copy this key now; it will not be shown again."}
        />
      ) : null}

      <SettingsSection title={isGerman ? "API-Schlüssel" : "API keys"} icon={<KeyRound className="size-3.5" />}>
        {isLoading ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : isError ? (
          <p className={emptyNote}>
            {isGerman ? "API-Schlüssel konnten nicht geladen werden." : "API keys could not be loaded."}
          </p>
        ) : keys?.length ? (
          <div className="space-y-1.5">
            {keys.map((key) => (
              <KeyRow
                key={key.id}
                apiKey={key}
                isGerman={isGerman}
                pending={revoke.isPending && revoke.variables === key.id}
                onRevoke={() => setRevokeTarget({ id: key.id, name: key.name, prefix: key.prefix })}
              />
            ))}
          </div>
        ) : (
          <p className={emptyNote}>{isGerman ? "Noch keine API-Schlüssel." : "No API keys yet."}</p>
        )}
      </SettingsSection>
      <ConfirmDeleteDialog
        target={revokeTarget ? {
          title: isGerman ? "API-Schlüssel widerrufen?" : "Revoke this API key?",
          description: isGerman
            ? `„${revokeTarget.name}“ (${revokeTarget.prefix}…) funktioniert danach sofort nicht mehr. Das lässt sich nicht rückgängig machen.`
            : `“${revokeTarget.name}” (${revokeTarget.prefix}…) will stop working immediately. This cannot be undone.`,
          action: isGerman ? "Widerrufen" : "Revoke key",
          cancel: isGerman ? "Behalten" : "Keep key",
        } : null}
        pending={revoke.isPending}
        onCancel={() => { if (!revoke.isPending) setRevokeTarget(null); }}
        onConfirm={() => { if (revokeTarget && !revoke.isPending) revoke.mutate(revokeTarget.id); }}
      />
    </div>
  );
}
