"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Loader2, Plus, Trash2, Webhook } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { SecretReveal, SettingsSection } from "@/components/settings/settings-section";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useWebhooks } from "@/hooks/queries";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

const WEBHOOK_EVENTS = [
  { name: "run.completed", hint: { en: "a search finished", de: "eine Suche ist fertig" } },
  { name: "run.failed", hint: { en: "a search failed", de: "eine Suche ist fehlgeschlagen" } },
  { name: "run.awaiting_approval", hint: { en: "a protocol waits at the gate", de: "ein Protokoll wartet auf Freigabe" } },
  { name: "run.retraction_alert", hint: { en: "an included work was retracted", de: "ein eingeschlossenes Werk wurde zurückgezogen" } },
] as const;

/** A first check only: the API also refuses private address literals and rechecks resolved hosts on delivery. */
function isAcceptedTarget(value: string) {
  try {
    const parsed = new URL(value.trim());
    return (parsed.protocol === "https:" || parsed.protocol === "http:")
      && parsed.hostname !== ""
      && parsed.hostname !== "localhost";
  } catch {
    return false;
  }
}

export default function WebhookSettings() {
  const { me } = useAuth();
  const isGerman = me?.language === "de";
  const isOwner = me?.role === "owner";
  const queryClient = useQueryClient();
  const { data: hooks, isLoading } = useWebhooks(isOwner);
  const [url, setUrl] = useState("");
  const [selectedEvents, setSelectedEvents] = useState<string[]>([]);
  const [revealed, setRevealed] = useState<string | null>(null);
  const [removeWebhookTarget, setRemoveWebhookTarget] = useState<{ id: number; url: string } | null>(null);
  const create = useMutation({
    mutationFn: () => api.createWebhook(url.trim(), selectedEvents),
    onSuccess: (result) => {
      setUrl("");
      setSelectedEvents([]);
      setRevealed(result.secret);
      void queryClient.invalidateQueries({ queryKey: ["webhooks"] });
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Webhook creation failed."),
  });
  const remove = useMutation({
    mutationFn: (id: number) => api.deleteWebhook(id),
    onSuccess: (_result, webhookId) => {
      setRemoveWebhookTarget((current) => current?.id === webhookId ? null : current);
      toast.success(isGerman ? "Webhook gelöscht." : "Webhook deleted.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Webhook deletion failed."),
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ["webhooks"] }),
  });

  if (!me) return <Loader2 className="mx-auto my-10 size-5 animate-spin text-muted-foreground" />;

  if (!isOwner) {
    return (
      <div className="mx-auto max-w-3xl">
        <SettingsSection title={isGerman ? "Workspace-Webhooks" : "Workspace webhooks"} icon={<Webhook className="size-3.5" />}>
          <div className="rounded-2xl bg-secondary/45 p-5">
            <p className="text-[0.875rem] font-medium text-foreground">
              {isGerman ? "Nur für Inhaber des Workspace" : "Workspace owner access only"}
            </p>
            <p className="mt-1 text-[0.75rem] leading-relaxed text-muted-foreground">
              {isGerman
                ? "Nur Inhaber des Workspace können Signatur-Schlüssel erstellen oder Workspace-Ereignisse an externe Dienste senden."
                : "Only the workspace owner can create signing secrets or send workspace events to an external service."}
            </p>
          </div>
        </SettingsSection>
      </div>
    );
  }

  const ready = isAcceptedTarget(url) && !create.isPending;

  return (
    <div className="mx-auto max-w-3xl space-y-4">
      <p className="text-[0.78125rem] leading-relaxed text-muted-foreground">
        {isGerman
          ? "Benachrichtige deine eigenen Dienste, wenn in diesem Workspace etwas passiert. Zustellungen sind mit HMAC-SHA256 signiert, damit du prüfen kannst, dass sie von diesem Server stammen."
          : "Notify your own services when something happens in this workspace. Deliveries are signed with HMAC-SHA256 so you can verify they came from this server."}
      </p>

      <SettingsSection
        title={isGerman ? "Neuer Webhook" : "New webhook"}
        description={isGerman
          ? "Nutze eine öffentliche Adresse, möglichst HTTPS. Dieser Server lehnt localhost und Ziele in privaten Netzen ab."
          : "Use a public address, preferably HTTPS. This server refuses localhost and private network targets."}
        icon={<Plus className="size-3.5" />}
      >
        <form
          method="post"
          className="space-y-2.5"
          onSubmit={(event) => {
            event.preventDefault();
            if (ready) create.mutate();
          }}
        >
          <div className="space-y-1.5">
            <Label htmlFor="webhook-url">Endpoint URL</Label>
            <Input
              id="webhook-url"
              type="url"
              inputMode="url"
              placeholder="https://example.org/hooks/sixsentences"
              className="h-9 rounded-lg font-mono text-[0.78125rem]"
              value={url}
              onChange={(event) => setUrl(event.target.value)}
            />
          </div>
          <div role="group" aria-label={isGerman ? "Ereignisse" : "Events"} className="flex flex-wrap gap-1.5">
            {WEBHOOK_EVENTS.map((event) => {
              const active = selectedEvents.includes(event.name);
              return (
                <button
                  key={event.name}
                  type="button"
                  title={isGerman ? event.hint.de : event.hint.en}
                  aria-pressed={active}
                  onClick={() =>
                    setSelectedEvents((current) =>
                      active ? current.filter((name) => name !== event.name) : [...current, event.name])}
                  className={cn(
                    "cursor-pointer rounded-full border px-2.5 py-1 font-mono text-[0.65625rem] transition-colors",
                    active
                      ? "border-moss bg-accent text-moss"
                      : "border-border text-muted-foreground hover:text-foreground",
                  )}
                >
                  {event.name}
                </button>
              );
            })}
          </div>
          <p className="text-[0.6875rem] text-muted-foreground">
            {isGerman ? "Ohne Auswahl werden alle Ereignisse gesendet." : "With no event selected, every event is sent."}
          </p>
          <Button type="submit" size="sm" className="rounded-full" disabled={!ready}>
            {create.isPending ? <Loader2 className="size-3.5 animate-spin" /> : <Webhook className="size-3.5" />}
            {isGerman ? "Webhook erstellen" : "Create webhook"}
          </Button>
        </form>
      </SettingsSection>

      {revealed ? (
        <SecretReveal
          secret={revealed}
          note={isGerman
            ? "Signatur-Schlüssel jetzt sicher speichern; er wird nicht erneut angezeigt. Jede Zustellung trägt eine damit erstellte HMAC-SHA256-Signatur."
            : "Store this signing secret now; it will not be shown again. Every delivery carries an HMAC-SHA256 signature made with it."}
        />
      ) : null}

      <SettingsSection title="Webhooks" icon={<Webhook className="size-3.5" />}>
        {isLoading ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : hooks?.length ? (
          <div className="space-y-1.5">
            {hooks.map((hook) => (
              <div key={hook.id} className="flex items-center gap-3 rounded-xl border border-border px-3.5 py-2.5">
                <Webhook className="size-4 shrink-0 text-muted-foreground" />
                <div className="min-w-0 flex-1">
                  <p className="truncate font-mono text-[0.75rem]">{hook.url}</p>
                  <p className="text-[0.71875rem] text-muted-foreground">
                    {hook.events.length ? hook.events.join(", ") : (isGerman ? "Alle Ereignisse" : "All events")}
                  </p>
                </div>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="size-7 text-muted-foreground hover:text-destructive"
                  aria-label={isGerman ? `${hook.url} löschen` : `Delete ${hook.url}`}
                  disabled={remove.isPending}
                  onClick={() => setRemoveWebhookTarget({ id: hook.id, url: hook.url })}
                >
                  {remove.isPending && remove.variables === hook.id
                    ? <Loader2 className="size-3.5 animate-spin" />
                    : <Trash2 className="size-3.5" />}
                </Button>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-[0.75rem] text-muted-foreground">{isGerman ? "Keine Webhooks konfiguriert." : "No webhooks configured."}</p>
        )}
      </SettingsSection>
      <ConfirmDeleteDialog
        target={removeWebhookTarget ? {
          title: isGerman ? "Webhook löschen?" : "Delete this webhook?",
          description: isGerman
            ? `„${removeWebhookTarget.url}“ erhält danach keine Workspace-Ereignisse mehr. Das lässt sich nicht rückgängig machen.`
            : `“${removeWebhookTarget.url}” will stop receiving workspace events. This cannot be undone.`,
          action: isGerman ? "Webhook löschen" : "Delete webhook",
          cancel: isGerman ? "Webhook behalten" : "Keep webhook",
        } : null}
        pending={remove.isPending}
        onCancel={() => { if (!remove.isPending) setRemoveWebhookTarget(null); }}
        onConfirm={() => { if (removeWebhookTarget && !remove.isPending) remove.mutate(removeWebhookTarget.id); }}
      />
    </div>
  );
}
