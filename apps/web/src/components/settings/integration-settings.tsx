"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Database, Download, FileUp, Layers3, Loader2, Plus, RefreshCw, Trash2 } from "lucide-react";
import { useRef, useState } from "react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { SettingsSection } from "@/components/settings/settings-section";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { api, downloadReferenceConnector } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { formatDate, formatNumber } from "@/lib/format";
import type { ReferenceConnector } from "@/lib/types";

// Matches the API's limit on the text of one Citavi project export.
const CITAVI_EXPORT_MAX_CHARS = 8_000_000;
const EXPORT_FORMATS = [
  { id: "ris", label: "RIS" },
  { id: "bibtex", label: "BibTeX" },
  { id: "endnote", label: "ENW" },
] as const;

function itemCount(count: number, isGerman: boolean) {
  const formatted = formatNumber(count);
  if (isGerman) return `${formatted} ${count === 1 ? "Eintrag" : "Einträge"}`;
  return `${formatted} ${count === 1 ? "item" : "items"}`;
}

const EMPTY_ZOTERO = {
  name: "",
  apiKey: "",
  libraryType: "user" as "user" | "group",
  libraryId: "",
  collectionKey: "",
};

export default function IntegrationSettings() {
  const { me } = useAuth();
  const isGerman = me?.language === "de";
  const language = isGerman ? "de" : "en";
  const queryClient = useQueryClient();
  const { data: connectors, isLoading } = useQuery({
    queryKey: ["reference-connectors"],
    queryFn: api.referenceConnectors,
  });
  const [zotero, setZotero] = useState(EMPTY_ZOTERO);
  const [citaviName, setCitaviName] = useState("");
  const [citaviTarget, setCitaviTarget] = useState<string | null>(null);
  const [removeConnectorTarget, setRemoveConnectorTarget] = useState<{
    id: string;
    name: string;
    provider: ReferenceConnector["provider"];
  } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const refresh = () => void queryClient.invalidateQueries({ queryKey: ["reference-connectors"] });

  const connectZotero = useMutation({
    mutationFn: () =>
      api.createZoteroConnector({
        name: zotero.name.trim() || (isGerman ? "Zotero-Bibliothek" : "Zotero library"),
        api_key: zotero.apiKey.trim(),
        library_type: zotero.libraryType,
        library_id: zotero.libraryId.trim(),
        ...(zotero.collectionKey.trim() ? { collection_key: zotero.collectionKey.trim() } : {}),
      }),
    onSuccess: (connector) => {
      setZotero(EMPTY_ZOTERO);
      refresh();
      toast.success(isGerman
        ? `Zotero synchronisiert: ${itemCount(connector.item_count, true)}.`
        : `Zotero synced: ${itemCount(connector.item_count, false)}.`);
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Zotero could not be connected."),
  });
  const createCitavi = useMutation({
    mutationFn: () => api.createCitaviConnector(citaviName.trim()),
    onSuccess: () => {
      setCitaviName("");
      refresh();
      toast.success(isGerman ? "Citavi-Projekt angelegt." : "Citavi project connected.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Citavi project could not be created."),
  });
  const sync = useMutation({
    mutationFn: (id: string) => api.syncReferenceConnector(id),
    onSuccess: (connector) => {
      refresh();
      toast.success(isGerman
        ? `Aktuell: ${itemCount(connector.item_count, true)}.`
        : `Up to date: ${itemCount(connector.item_count, false)}.`);
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Synchronization failed."),
  });
  const importCitavi = useMutation({
    mutationFn: async ({ id, file }: { id: string; file: File }) => {
      const text = await file.text();
      if (text.length > CITAVI_EXPORT_MAX_CHARS) {
        throw new Error(isGerman
          ? "Dieser Export ist zu groß. Exportiere das Citavi-Projekt in kleineren Teilen."
          : "This export is too large. Export the Citavi project in smaller parts.");
      }
      return api.importCitaviConnector(id, { filename: file.name, text, replace: true });
    },
    onSuccess: (connector) => {
      refresh();
      toast.success(isGerman
        ? `Citavi importiert: ${itemCount(connector.item_count, true)}.`
        : `Citavi imported: ${itemCount(connector.item_count, false)}.`);
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Citavi import failed."),
  });
  const remove = useMutation({
    mutationFn: (id: string) => api.deleteReferenceConnector(id),
    onSuccess: (_result, connectorId) => {
      setRemoveConnectorTarget((current) => current?.id === connectorId ? null : current);
      toast.success(isGerman ? "Verbindung entfernt." : "Connection removed.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Integration could not be removed."),
    onSettled: refresh,
  });

  const zoteroReady = Boolean(zotero.apiKey.trim() && zotero.libraryId.trim());

  return (
    <div className="mx-auto max-w-3xl space-y-4">
      <p className="text-[0.78125rem] leading-relaxed text-muted-foreground">
        {isGerman
          ? "Verbinde genau die Bibliotheken, die der Research Agent verwenden darf. Zugangsdaten werden direkt an deinen konfigurierten API-Server übertragen."
          : "Connect only the libraries the research agent may use. Credentials are sent directly to your configured API server."}
      </p>

      <div className="grid gap-3 lg:grid-cols-2">
        <SettingsSection title="Zotero" icon={<Database className="size-3.5" />}>
          <form
            method="post"
            className="space-y-2.5"
            onSubmit={(event) => {
              event.preventDefault();
              if (zoteroReady && !connectZotero.isPending) connectZotero.mutate();
            }}
          >
            <p className="text-[0.75rem] leading-relaxed text-muted-foreground">
              {isGerman
                ? "Inkrementeller Sync von Einträgen, Sammlungen, Tags und Notizen. Der API-Key wird verschlüsselt gespeichert."
                : "Incremental sync of items, collections, tags and notes. The API key is stored encrypted."}
            </p>
            <div className="grid grid-cols-[minmax(0,1fr)_7.25rem] items-end gap-2">
              <div className="space-y-1.5">
                <Label htmlFor="zotero-name">{isGerman ? "Anzeigename" : "Display name"}</Label>
                <Input
                  id="zotero-name"
                  value={zotero.name}
                  placeholder={isGerman ? "Meine Bibliothek" : "My library"}
                  className="h-9 rounded-lg"
                  onChange={(event) => setZotero((current) => ({ ...current, name: event.target.value }))}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="zotero-library-type">{isGerman ? "Typ" : "Type"}</Label>
                <Select
                  value={zotero.libraryType}
                  onValueChange={(value) =>
                    setZotero((current) => ({ ...current, libraryType: value as "user" | "group" }))}
                >
                  <SelectTrigger id="zotero-library-type" className="h-9 w-full rounded-lg"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="user">{isGerman ? "Persönlich" : "Personal"}</SelectItem>
                    <SelectItem value="group">{isGerman ? "Gruppe" : "Group"}</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="zotero-key">Zotero API key</Label>
              <Input
                id="zotero-key"
                type="password"
                autoComplete="off"
                value={zotero.apiKey}
                className="h-9 rounded-lg font-mono text-[0.75rem]"
                onChange={(event) => setZotero((current) => ({ ...current, apiKey: event.target.value }))}
              />
            </div>
            <div className="grid grid-cols-2 items-end gap-2">
              <div className="space-y-1.5">
                <Label htmlFor="zotero-library">{isGerman ? "Nutzer- oder Gruppen-ID" : "User or group ID"}</Label>
                <Input
                  id="zotero-library"
                  value={zotero.libraryId}
                  className="h-9 rounded-lg font-mono text-[0.75rem]"
                  onChange={(event) => setZotero((current) => ({ ...current, libraryId: event.target.value }))}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="zotero-collection">{isGerman ? "Sammlungs-Key" : "Collection key"}</Label>
                <Input
                  id="zotero-collection"
                  value={zotero.collectionKey}
                  placeholder="Optional"
                  className="h-9 rounded-lg font-mono text-[0.75rem]"
                  onChange={(event) => setZotero((current) => ({ ...current, collectionKey: event.target.value }))}
                />
              </div>
            </div>
            <Button type="submit" size="sm" className="rounded-full" disabled={!zoteroReady || connectZotero.isPending}>
              {connectZotero.isPending ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}
              {isGerman ? "Zotero verbinden" : "Connect Zotero"}
            </Button>
          </form>
        </SettingsSection>

        <SettingsSection title="Citavi" icon={<Database className="size-3.5" />}>
          <form
            method="post"
            className="space-y-2.5"
            onSubmit={(event) => {
              event.preventDefault();
              if (citaviName.trim() && !createCitavi.isPending) createCitavi.mutate();
            }}
          >
            <p className="text-[0.75rem] leading-relaxed text-muted-foreground">
              {isGerman
                ? "Citavi bietet keine öffentliche Cloud-API. Lade Projekt-Exporte in RIS, BibTeX oder EndNote Tagged hoch; jeder Upload ersetzt den vorherigen. Notizen und Schlagwörter bleiben erhalten, und die Bibliothek lässt sich wieder Citavi-kompatibel exportieren."
                : "Citavi has no public cloud API. Upload project exports in RIS, BibTeX or EndNote Tagged; each upload replaces the previous one. Notes and keywords are kept, and the library exports back to Citavi."}
            </p>
            <div className="space-y-1.5">
              <Label htmlFor="citavi-name">{isGerman ? "Name des Citavi-Projekts" : "Citavi project name"}</Label>
              <Input
                id="citavi-name"
                value={citaviName}
                placeholder={isGerman ? "Forschungsprojekt" : "Research project"}
                className="h-9 rounded-lg"
                onChange={(event) => setCitaviName(event.target.value)}
              />
            </div>
            <Button
              type="submit"
              size="sm"
              variant="outline"
              className="rounded-full"
              disabled={!citaviName.trim() || createCitavi.isPending}
            >
              {createCitavi.isPending ? <Loader2 className="size-3.5 animate-spin" /> : <Plus className="size-3.5" />}
              {isGerman ? "Citavi-Projekt anlegen" : "Create Citavi project"}
            </Button>
          </form>
        </SettingsSection>
      </div>

      <input
        ref={fileRef}
        type="file"
        accept=".ris,.bib,.bibtex,.enw,text/plain"
        className="hidden"
        aria-hidden="true"
        tabIndex={-1}
        onChange={(event) => {
          const file = event.target.files?.[0];
          if (file && citaviTarget) importCitavi.mutate({ id: citaviTarget, file });
          event.target.value = "";
        }}
      />

      <SettingsSection
        title={isGerman ? "Verbundene Bibliotheken" : "Connected libraries"}
        icon={<Layers3 className="size-3.5" />}
      >
        {isLoading ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : connectors?.length ? (
          <div className="grid gap-2 lg:grid-cols-2">
            {connectors.map((connector) => (
              <div key={connector.id} className="rounded-xl border border-border bg-card p-3.5">
                <div className="flex items-start gap-3">
                  <span className="grid size-8 shrink-0 place-items-center rounded-full bg-accent text-moss">
                    <Database className="size-3.5" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <div className="flex items-center gap-2">
                      <p className="truncate text-[0.8125rem] font-medium">{connector.name}</p>
                      <Badge variant="secondary" className="rounded-full text-[0.59375rem] uppercase">
                        {connector.provider}
                      </Badge>
                    </div>
                    <p className="mt-0.5 font-mono text-[0.625rem] uppercase tracking-[0.18em] text-muted-foreground">
                      {itemCount(connector.item_count, isGerman)}
                      {connector.last_synced_at
                        ? ` · ${formatDate(connector.last_synced_at, language)}`
                        : (isGerman ? " · noch nicht synchronisiert" : " · not synced")}
                    </p>
                  </div>
                  <Button
                    type="button"
                    variant="ghost"
                    size="icon"
                    className="size-7 text-muted-foreground hover:text-destructive"
                    aria-label={isGerman ? `${connector.name} entfernen` : `Remove ${connector.name}`}
                    disabled={
                      remove.isPending
                      || (sync.isPending && sync.variables === connector.id)
                      || (importCitavi.isPending && importCitavi.variables?.id === connector.id)
                    }
                    onClick={() => setRemoveConnectorTarget({
                      id: connector.id,
                      name: connector.name,
                      provider: connector.provider,
                    })}
                  >
                    {remove.isPending && remove.variables === connector.id
                      ? <Loader2 className="size-3.5 animate-spin" />
                      : <Trash2 className="size-3.5" />}
                  </Button>
                </div>
                <div className="mt-3 flex flex-wrap gap-1.5">
                  {connector.provider === "zotero" ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      className="h-7 rounded-full px-2.5 text-[0.6875rem]"
                      disabled={sync.isPending}
                      onClick={() => sync.mutate(connector.id)}
                    >
                      {sync.isPending && sync.variables === connector.id
                        ? <Loader2 className="size-3 animate-spin" />
                        : <RefreshCw className="size-3" />}
                      {isGerman ? "Jetzt synchronisieren" : "Sync now"}
                    </Button>
                  ) : (
                    <>
                      <Button
                        type="button"
                        size="sm"
                        variant="outline"
                        className="h-7 rounded-full px-2.5 text-[0.6875rem]"
                        disabled={importCitavi.isPending}
                        onClick={() => {
                          setCitaviTarget(connector.id);
                          fileRef.current?.click();
                        }}
                      >
                        {importCitavi.isPending && importCitavi.variables?.id === connector.id
                          ? <Loader2 className="size-3 animate-spin" />
                          : <FileUp className="size-3" />}
                        {isGerman ? "Neuen Export laden" : "Load new export"}
                      </Button>
                      <div className="flex gap-0.5">
                      {EXPORT_FORMATS.map((format) => (
                        <Button
                          key={format.id}
                          type="button"
                          size="sm"
                          variant="ghost"
                          className="h-7 rounded-full px-2 text-[0.65625rem]"
                          aria-label={isGerman
                            ? `${connector.name} als ${format.label} herunterladen`
                            : `Download ${connector.name} as ${format.label}`}
                          onClick={() => {
                            downloadReferenceConnector(connector.id, format.id).catch((error) =>
                              toast.error(error instanceof Error ? error.message : "Download failed."));
                          }}
                        >
                          <Download className="size-3" /> {format.label}
                        </Button>
                      ))}
                      </div>
                    </>
                  )}
                </div>
              </div>
            ))}
          </div>
        ) : (
          <p className="text-[0.75rem] text-muted-foreground">
            {isGerman ? "Noch keine Bibliothek verbunden." : "No libraries connected yet."}
          </p>
        )}
      </SettingsSection>
      <ConfirmDeleteDialog
        target={removeConnectorTarget ? {
          title: isGerman ? "Bibliotheksverbindung entfernen?" : "Remove library connection?",
          description: isGerman
            ? `„${removeConnectorTarget.name}“ (${removeConnectorTarget.provider}) wird getrennt, und die synchronisierten Referenzen werden entfernt. Dokumente in deiner Library bleiben erhalten.`
            : `“${removeConnectorTarget.name}” (${removeConnectorTarget.provider}) will be disconnected and its synced references removed. Documents in your Library stay.`,
          action: isGerman ? "Verbindung entfernen" : "Remove connection",
          cancel: isGerman ? "Verbindung behalten" : "Keep connection",
        } : null}
        pending={remove.isPending}
        onCancel={() => { if (!remove.isPending) setRemoveConnectorTarget(null); }}
        onConfirm={() => { if (removeConnectorTarget && !remove.isPending) remove.mutate(removeConnectorTarget.id); }}
      />
    </div>
  );
}
