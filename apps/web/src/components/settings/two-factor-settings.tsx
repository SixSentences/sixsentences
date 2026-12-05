"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Check, Copy, Download, Loader2, ShieldCheck, Smartphone } from "lucide-react";
import QRCode from "qrcode";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { SecretReveal, SettingsSection } from "@/components/settings/settings-section";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import type { TwoFactorSetup } from "@/lib/types";

const STATUS_KEY = ["two-factor-status"];

function downloadText(text: string, filename: string) {
  const url = URL.createObjectURL(new Blob([text], { type: "text/plain;charset=utf-8" }));
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  URL.revokeObjectURL(url);
}

function RecoveryCodes({
  codes,
  isGerman,
  onDone,
}: {
  codes: string[];
  isGerman: boolean;
  onDone: () => void;
}) {
  const text = ["SixSentences_ recovery codes", "", ...codes, "", "Each code can be used once."].join("\n");

  return (
    <SettingsSection
      title={isGerman ? "Recovery-Codes sichern" : "Save recovery codes"}
      icon={<ShieldCheck className="size-3.5" />}
      className="border-moss/40 bg-accent/30"
    >
      <p className="max-w-2xl text-[0.78125rem] leading-relaxed text-muted-foreground">
        {isGerman
          ? "Diese Codes werden nur einmal angezeigt. Bewahre sie außerhalb dieses Geräts auf. Jeder Code kann genau einmal verwendet werden."
          : "These codes are shown once. Store them somewhere outside this device. Each code can be used exactly once."}
      </p>
      <div className="mt-3 grid gap-2 rounded-xl border border-border bg-background p-3 sm:grid-cols-2">
        {codes.map((code) => (
          <code
            key={code}
            className="rounded-md bg-secondary/60 px-2.5 py-1.5 text-center font-mono text-[0.75rem] tracking-[0.08em]"
          >
            {code}
          </code>
        ))}
      </div>
      <div className="mt-3 flex flex-wrap justify-end gap-2">
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="rounded-full"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(text);
              toast.success(isGerman ? "Codes kopiert." : "Codes copied.");
            } catch {
              toast.error(isGerman
                ? "Kopieren nicht möglich. Lade die Codes stattdessen herunter."
                : "Copying failed. Download the codes instead.");
            }
          }}
        >
          <Copy className="size-3.5" />
          {isGerman ? "Alle kopieren" : "Copy all"}
        </Button>
        <Button
          type="button"
          variant="outline"
          size="sm"
          className="rounded-full"
          onClick={() => downloadText(text, "sixsentences-recovery-codes.txt")}
        >
          <Download className="size-3.5" />
          {isGerman ? "Herunterladen" : "Download"}
        </Button>
        <Button type="button" size="sm" className="rounded-full" onClick={onDone}>
          <Check className="size-3.5" />
          {isGerman ? "Ich habe sie gesichert" : "I saved them"}
        </Button>
      </div>
    </SettingsSection>
  );
}

export default function TwoFactorSettings() {
  const { me, refresh } = useAuth();
  const isGerman = me?.language === "de";
  const queryClient = useQueryClient();
  const status = useQuery({ queryKey: STATUS_KEY, queryFn: api.twoFactorStatus });
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [setup, setSetup] = useState<TwoFactorSetup | null>(null);
  const [qr, setQr] = useState<{ uri: string; dataUrl: string | null } | null>(null);
  const [recoveryCodes, setRecoveryCodes] = useState<string[]>([]);
  const enabled = me?.two_factor_enabled ?? false;

  useEffect(() => {
    if (!setup) return;
    let active = true;
    const uri = setup.otpauth_uri;
    QRCode.toDataURL(uri, {
      width: 216,
      margin: 1,
      errorCorrectionLevel: "M",
      color: { dark: "#0b2c24", light: "#ffffff" },
    })
      .then((dataUrl) => {
        if (active) setQr({ uri, dataUrl });
      })
      .catch(() => {
        if (active) setQr({ uri, dataUrl: null });
      });
    return () => {
      active = false;
    };
  }, [setup]);

  function resetInputs() {
    setPassword("");
    setCode("");
  }

  async function refreshStatus() {
    await queryClient.invalidateQueries({ queryKey: STATUS_KEY });
    await refresh();
  }

  const beginSetup = useMutation({
    mutationFn: () => api.setupTwoFactor(password),
    onSuccess: (result) => {
      setSetup(result);
      resetInputs();
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Two-factor setup failed."),
  });
  const confirmSetup = useMutation({
    mutationFn: () => api.enableTwoFactor(code),
    onSuccess: async (result) => {
      setRecoveryCodes(result.recovery_codes);
      setSetup(null);
      resetInputs();
      await refreshStatus();
      toast.success(isGerman
        ? "Zwei-Faktor-Authentifizierung ist jetzt aktiv."
        : "Two-factor authentication is now active.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Verification failed."),
  });
  const regenerateCodes = useMutation({
    mutationFn: () => api.regenerateTwoFactorRecoveryCodes(password, code.trim()),
    onSuccess: async (result) => {
      setRecoveryCodes(result.recovery_codes);
      resetInputs();
      await refreshStatus();
      toast.success(isGerman ? "Neue Recovery-Codes wurden erstellt." : "New recovery codes were created.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Recovery codes could not be replaced."),
  });
  const disable = useMutation({
    mutationFn: () => api.disableTwoFactor(password, code.trim()),
    onSuccess: async () => {
      setRecoveryCodes([]);
      setSetup(null);
      resetInputs();
      await refreshStatus();
      toast.success(isGerman
        ? "Zwei-Faktor-Authentifizierung wurde deaktiviert."
        : "Two-factor authentication was disabled.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Two-factor update failed."),
  });

  if (!me) return null;
  const title = isGerman ? "Zwei-Faktor-Authentifizierung" : "Two-factor authentication";

  if (recoveryCodes.length > 0) {
    return <RecoveryCodes codes={recoveryCodes} isGerman={isGerman} onDone={() => setRecoveryCodes([])} />;
  }

  if (setup) {
    const qrForSetup = qr?.uri === setup.otpauth_uri ? qr : null;
    return (
      <SettingsSection
        title={isGerman ? "Authenticator verbinden" : "Connect authenticator"}
        icon={<Smartphone className="size-3.5" />}
      >
        <div className="grid items-start gap-5 md:grid-cols-[14rem_1fr]">
          <div className="grid min-h-56 place-items-center rounded-xl border border-border bg-white p-3">
            {qrForSetup?.dataUrl ? (
              // The QR image is generated locally from the server-provided setup URI.
              // eslint-disable-next-line @next/next/no-img-element
              <img
                src={qrForSetup.dataUrl}
                alt={isGerman ? "QR-Code für die Authenticator-App" : "Authenticator app QR code"}
                className="size-[13.5rem]"
              />
            ) : qrForSetup ? (
              <p className="px-2 text-center text-[0.75rem] leading-relaxed text-neutral-600">
                {isGerman
                  ? "Der QR-Code konnte nicht erzeugt werden. Gib den Schlüssel manuell ein."
                  : "The QR code could not be drawn. Enter the key manually."}
              </p>
            ) : (
              <Loader2 className="size-5 animate-spin text-neutral-600" />
            )}
          </div>
          <div>
            <p className="text-[0.875rem] font-medium">
              {isGerman
                ? "1. QR-Code mit deiner Authenticator-App scannen"
                : "1. Scan the QR code with your authenticator app"}
            </p>
            <p className="mt-1 text-[0.75rem] leading-relaxed text-muted-foreground">
              {isGerman
                ? "Kompatibel mit 1Password, Google Authenticator, Microsoft Authenticator, Authy und anderen TOTP-Apps."
                : "Works with 1Password, Google Authenticator, Microsoft Authenticator, Authy and other TOTP apps."}
            </p>
            <div className="mt-3">
              <SecretReveal
                secret={setup.secret}
                note={isGerman
                  ? "Falls du nicht scannen kannst, gib diesen Schlüssel manuell ein."
                  : "If you cannot scan the code, enter this key manually."}
              />
            </div>
            <p className="mt-4 text-[0.875rem] font-medium">
              {isGerman ? "2. Den sechsstelligen Code bestätigen" : "2. Confirm the six-digit code"}
            </p>
            <form
              method="post"
              className="mt-2 flex flex-col gap-2 sm:flex-row"
              onSubmit={(event) => {
                event.preventDefault();
                if (code.length === 6 && !confirmSetup.isPending) confirmSetup.mutate();
              }}
            >
              <Input
                value={code}
                onChange={(event) => setCode(event.target.value.replace(/\D/g, "").slice(0, 6))}
                autoComplete="one-time-code"
                inputMode="numeric"
                placeholder="000000"
                aria-label={isGerman ? "Authentifizierungscode" : "Authentication code"}
                className="h-9 rounded-lg font-mono tracking-[0.16em] sm:max-w-52"
              />
              <Button
                type="submit"
                size="sm"
                disabled={code.length !== 6 || confirmSetup.isPending}
                className="h-9 rounded-full"
              >
                {confirmSetup.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
                {isGerman ? "Aktivieren" : "Enable"}
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="sm"
                className="h-9 rounded-full"
                disabled={confirmSetup.isPending}
                onClick={() => {
                  setSetup(null);
                  setCode("");
                }}
              >
                {isGerman ? "Abbrechen" : "Cancel"}
              </Button>
            </form>
          </div>
        </div>
      </SettingsSection>
    );
  }

  if (!enabled) {
    return (
      <SettingsSection
        title={title}
        icon={<ShieldCheck className="size-3.5" />}
        action={(
          <Badge variant="secondary" className="rounded-full">
            {isGerman ? "Nicht aktiv" : "Not enabled"}
          </Badge>
        )}
      >
        <div className="flex flex-col justify-between gap-4 md:flex-row md:items-end">
          <div className="max-w-xl">
            <p className="text-[0.875rem] font-medium">
              {isGerman ? "Schütze dein Konto zusätzlich" : "Add another layer of protection"}
            </p>
            <p className="mt-1 text-[0.75rem] leading-relaxed text-muted-foreground">
              {isGerman
                ? "Beim Anmelden brauchst du neben deinem Passwort einen zeitlich begrenzten Code aus einer Authenticator-App."
                : "Signing in will require your password and a time-limited code from an authenticator app."}
            </p>
          </div>
          <form
            method="post"
            className="flex w-full flex-col gap-2 sm:flex-row md:max-w-md"
            onSubmit={(event) => {
              event.preventDefault();
              if (password && !beginSetup.isPending) beginSetup.mutate();
            }}
          >
            <Input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              placeholder={isGerman ? "Aktuelles Passwort" : "Current password"}
              aria-label={isGerman ? "Aktuelles Passwort" : "Current password"}
              className="h-9 rounded-lg"
            />
            <Button
              type="submit"
              size="sm"
              disabled={!password || beginSetup.isPending}
              className="h-9 shrink-0 rounded-full"
            >
              {beginSetup.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
              {isGerman ? "Einrichten" : "Set up"}
            </Button>
          </form>
        </div>
      </SettingsSection>
    );
  }

  const remaining = status.data?.recovery_codes_remaining;
  const managing = regenerateCodes.isPending || disable.isPending;
  const ready = Boolean(password) && Boolean(code.trim()) && !managing;
  return (
    <SettingsSection
      title={title}
      icon={<ShieldCheck className="size-3.5" />}
      action={(
        <Badge className="rounded-full bg-moss-surface/15 text-foreground">
          <Check className="size-3" />
          {isGerman ? "Aktiv" : "Enabled"}
        </Badge>
      )}
    >
      <div className="grid gap-4 lg:grid-cols-[1fr_1.25fr]">
        <div>
          <p className="text-[0.875rem] font-medium">
            {isGerman ? "Dein Konto ist geschützt" : "Your account is protected"}
          </p>
          <p className="mt-1 text-[0.75rem] leading-relaxed text-muted-foreground">
            {remaining === undefined
              ? (isGerman ? "Jeder Recovery-Code kann nur einmal verwendet werden." : "Each recovery code can only be used once.")
              : isGerman
                ? `${remaining} Recovery-Code${remaining === 1 ? " ist" : "s sind"} noch verfügbar. Jeder Code kann nur einmal verwendet werden.`
                : `${remaining} recovery code${remaining === 1 ? " remains" : "s remain"}. Each code can only be used once.`}
          </p>
        </div>
        <div className="rounded-xl border border-border bg-secondary/25 p-3">
          <p className="text-[0.75rem] font-medium">
            {isGerman ? "Sicherheitsänderung bestätigen" : "Confirm security change"}
          </p>
          <p className="mt-0.5 text-[0.6875rem] leading-relaxed text-muted-foreground">
            {isGerman
              ? "Neue Codes ersetzen die bisherigen. Deaktivieren meldet deine anderen Sitzungen ab."
              : "New codes replace the current ones. Disabling signs out your other sessions."}
          </p>
          <div className="mt-2 grid gap-2 sm:grid-cols-2 lg:grid-cols-1">
            <Input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              autoComplete="current-password"
              placeholder={isGerman ? "Aktuelles Passwort" : "Current password"}
              aria-label={isGerman ? "Aktuelles Passwort" : "Current password"}
              className="h-9 rounded-lg"
            />
            <Input
              value={code}
              onChange={(event) => setCode(event.target.value)}
              autoComplete="one-time-code"
              maxLength={32}
              placeholder={isGerman ? "TOTP- oder Recovery-Code" : "TOTP or recovery code"}
              aria-label={isGerman ? "Authentifizierungs- oder Recovery-Code" : "Authentication or recovery code"}
              className="h-9 rounded-lg font-mono"
            />
          </div>
          <div className="mt-2 flex flex-wrap justify-end gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!ready}
              className="h-8 rounded-full text-[0.75rem]"
              onClick={() => regenerateCodes.mutate()}
            >
              {regenerateCodes.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
              {isGerman ? "Neue Recovery-Codes" : "New recovery codes"}
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={!ready}
              className="h-8 rounded-full text-[0.75rem] text-destructive hover:bg-destructive/10 hover:text-destructive"
              onClick={() => disable.mutate()}
            >
              {disable.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
              {isGerman ? "Deaktivieren" : "Disable"}
            </Button>
          </div>
        </div>
      </div>
    </SettingsSection>
  );
}
