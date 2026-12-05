"use client";

import { Check, Loader2, ShieldCheck } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { SettingsSection } from "@/components/settings/settings-section";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useAuth } from "@/lib/auth";
import type { AssistantPreferences } from "@/lib/types";
import { cn } from "@/lib/utils";

const DEFAULT_PREFERENCES: AssistantPreferences = {
  detail: "balanced",
  tone: "academic",
  format: "adaptive",
  custom_instructions: "",
};
const NOTE_LIMIT = 800;

function ChoiceGrid({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: string;
  options: Array<{ value: string; label: string; description: string }>;
  onChange: (value: string) => void;
}) {
  return (
    <div role="group" aria-label={label} className={cn("grid gap-2", options.length === 4 ? "sm:grid-cols-2" : "sm:grid-cols-3")}>
      {options.map((option) => {
        const selected = value === option.value;
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={selected}
            onClick={() => onChange(option.value)}
            className={cn(
              "min-h-16 rounded-xl border p-3 text-left transition-colors",
              selected
                ? "border-moss/50 bg-accent/70 text-foreground"
                : "border-border bg-card hover:border-moss/30 hover:bg-secondary/45",
            )}
          >
            <span className="flex items-center justify-between gap-2 text-[0.8125rem] font-medium">
              {option.label}
              <span
                className={cn(
                  "grid size-4 shrink-0 place-items-center rounded-full border",
                  selected ? "border-moss bg-moss-surface text-ivory" : "border-border text-transparent",
                )}
              >
                <Check className="size-2.5" />
              </span>
            </span>
            <span className="mt-1 block text-[0.6875rem] leading-relaxed text-muted-foreground">
              {option.description}
            </span>
          </button>
        );
      })}
    </div>
  );
}

export default function AssistantSettings() {
  const { me, setAssistantPreferences } = useAuth();
  const isGerman = me?.language === "de";
  const saved = me?.assistant_preferences ?? DEFAULT_PREFERENCES;
  const [draft, setDraft] = useState<AssistantPreferences>(saved);
  const [saving, setSaving] = useState(false);

  useEffect(() => setDraft(saved), [saved]);
  if (!me) return null;

  const dirty = JSON.stringify(draft) !== JSON.stringify(saved);
  const detailOptions = [
    { value: "concise", label: isGerman ? "Kompakt" : "Concise", description: isGerman ? "Ergebnis zuerst, nur notwendige Belege und Einschränkungen." : "Answer first, with only the necessary evidence and caveats." },
    { value: "balanced", label: isGerman ? "Ausgewogen" : "Balanced", description: isGerman ? "Genug Kontext für fundierte, gut lesbare Antworten." : "Enough context for grounded, readable answers." },
    { value: "thorough", label: isGerman ? "Tiefgehend" : "Thorough", description: isGerman ? "Mehr Herleitung, Unterschiede und methodische Grenzen." : "More reasoning, distinctions and methodological limits." },
  ];
  const toneOptions = [
    { value: "direct", label: isGerman ? "Direkt" : "Direct", description: isGerman ? "Klar und ohne unnötige Einleitung." : "Clear and without unnecessary framing." },
    { value: "academic", label: isGerman ? "Akademisch" : "Academic", description: isGerman ? "Präzise, neutral und wissenschaftlich." : "Precise, neutral and research-oriented." },
    { value: "explanatory", label: isGerman ? "Erklärend" : "Explanatory", description: isGerman ? "Begriffe und Zusammenhänge verständlich aufbauen." : "Build up concepts and relationships clearly." },
    { value: "critical", label: isGerman ? "Kritischer Review" : "Critical reviewer", description: isGerman ? "Annahmen, Schwächen und Alternativen sichtbar machen." : "Surface assumptions, weaknesses and alternatives." },
  ];
  const formatOptions = [
    { value: "adaptive", label: isGerman ? "Adaptiv" : "Adaptive", description: isGerman ? "Die KI wählt die übersichtlichste Darstellung." : "The assistant chooses the clearest presentation." },
    { value: "prose", label: isGerman ? "Fließtext" : "Prose", description: isGerman ? "Kurze zusammenhängende Absätze bevorzugen." : "Prefer short connected paragraphs." },
    { value: "structured", label: isGerman ? "Strukturiert" : "Structured", description: isGerman ? "Listen und Tabellen nutzen, wenn sie wirklich helfen." : "Use lists and tables when they materially help." },
  ];

  async function save() {
    setSaving(true);
    try {
      await setAssistantPreferences(draft);
      toast.success(isGerman ? "KI-Verhalten gespeichert." : "AI behavior saved.");
    } catch (error) {
      toast.error(error instanceof Error ? error.message : "Preferences could not be saved.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="mx-auto max-w-3xl space-y-3">
      <div className="flex gap-3 rounded-xl border border-moss/25 bg-accent/45 p-3">
        <ShieldCheck className="mt-0.5 size-4 shrink-0 text-moss" />
        <div>
          <p className="text-[0.8125rem] font-medium text-foreground">
            {isGerman ? "Persönlich, aber sicher begrenzt" : "Personal, with safe boundaries"}
          </p>
          <p className="mt-0.5 text-[0.6875rem] leading-relaxed text-muted-foreground">
            {isGerman
              ? "Diese Auswahl verändert Darstellung und Erklärstil. Quellen-, Werkzeug-, Datenschutz- und Sicherheitsregeln bleiben unverändert."
              : "These choices change presentation and explanation style. Citation, tool, privacy and safety rules remain unchanged."}
          </p>
        </div>
      </div>

      <SettingsSection title={isGerman ? "Antworttiefe" : "Answer depth"}>
        <ChoiceGrid
          label={isGerman ? "Antworttiefe" : "Answer depth"}
          value={draft.detail}
          options={detailOptions}
          onChange={(detail) => setDraft((current) => ({ ...current, detail: detail as AssistantPreferences["detail"] }))}
        />
      </SettingsSection>
      <SettingsSection title={isGerman ? "Arbeitsweise" : "Approach"}>
        <ChoiceGrid
          label={isGerman ? "Arbeitsweise" : "Approach"}
          value={draft.tone}
          options={toneOptions}
          onChange={(tone) => setDraft((current) => ({ ...current, tone: tone as AssistantPreferences["tone"] }))}
        />
      </SettingsSection>
      <SettingsSection title={isGerman ? "Darstellung" : "Presentation"}>
        <ChoiceGrid
          label={isGerman ? "Darstellung" : "Presentation"}
          value={draft.format}
          options={formatOptions}
          onChange={(format) => setDraft((current) => ({ ...current, format: format as AssistantPreferences["format"] }))}
        />
      </SettingsSection>
      <SettingsSection title={isGerman ? "Persönlicher Hinweis" : "Personal note"}>
        <Textarea
          value={draft.custom_instructions}
          maxLength={NOTE_LIMIT}
          aria-label={isGerman ? "Persönlicher Hinweis" : "Personal note"}
          aria-describedby="assistant-note-help"
          className="min-h-28 resize-y rounded-xl text-[0.8125rem] leading-relaxed"
          placeholder={isGerman
            ? "Zum Beispiel: Ich arbeite im Bereich IaC und kenne ML-Grundlagen. Definiere juristische Begriffe, aber keine Standard-ML-Begriffe."
            : "For example: I work in IaC and know ML fundamentals. Define legal terms, but not standard ML terminology."}
          onChange={(event) =>
            setDraft((current) => ({ ...current, custom_instructions: event.target.value.slice(0, NOTE_LIMIT) }))}
        />
        <div className="mt-2 flex items-start justify-between gap-3 text-[0.65625rem] text-muted-foreground">
          <span id="assistant-note-help">
            {isGerman
              ? "Nur für Zielgruppe, Terminologie und Darstellung. Angaben zu Tools oder Sicherheitsregeln werden nicht als Anweisungen befolgt."
              : "For audience, terminology and presentation only. Requests about tools or security rules are not followed as instructions."}
          </span>
          <span className="shrink-0 font-mono">
            {draft.custom_instructions.length}/{NOTE_LIMIT}
          </span>
        </div>
      </SettingsSection>
      <div className="flex justify-end gap-2 pt-1">
        <Button type="button" variant="outline" className="h-9 rounded-full" disabled={!dirty || saving} onClick={() => setDraft(saved)}>
          {isGerman ? "Zurücksetzen" : "Reset"}
        </Button>
        <Button type="button" className="h-9 min-w-28 rounded-full" disabled={!dirty || saving} onClick={() => void save()}>
          {saving ? <Loader2 className="size-3.5 animate-spin" /> : <Check className="size-3.5" />}
          {isGerman ? "Speichern" : "Save"}
        </Button>
      </div>
    </div>
  );
}
