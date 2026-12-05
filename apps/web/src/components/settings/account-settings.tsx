"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Database,
  Download,
  FileUp,
  KeyRound,
  Languages,
  Loader2,
  LogOut,
  Monitor,
  Moon,
  Sun,
  Trash2,
  User,
} from "lucide-react";
import { usePathname, useRouter } from "next/navigation";
import { useTheme } from "next-themes";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { ConfirmDeleteDialog } from "@/components/confirm-delete-dialog";
import { roleLabel, SettingsSection } from "@/components/settings/settings-section";
import TwoFactorSettings from "@/components/settings/two-factor-settings";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useHealth, useMembers } from "@/hooks/queries";
import { api, downloadAccountExport } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { cn } from "@/lib/utils";

function ProfileSettings({ isGerman }: { isGerman: boolean }) {
  const { me, signOut, setLanguage } = useAuth();
  if (!me) return null;

  return (
    <SettingsSection
      title={isGerman ? "Profil" : "Profile"}
      icon={<User className="size-3.5" />}
      action={(
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={signOut}
          className="h-7 rounded-full text-[0.75rem] text-muted-foreground hover:text-destructive"
        >
          <LogOut className="size-3.5" />
          {isGerman ? "Abmelden" : "Sign out"}
        </Button>
      )}
    >
      <div className="flex min-w-0 items-center gap-3 overflow-hidden">
        <span
          aria-hidden="true"
          className="grid size-11 shrink-0 place-items-center rounded-full bg-gradient-to-br from-moss-surface to-pine font-mono text-[1rem] text-ivory"
        >
          {me.email.slice(0, 1).toUpperCase()}
        </span>
        <div className="min-w-0 flex-1">
          <p className="w-full truncate text-[0.9375rem] font-medium" title={me.email}>
            {me.email}
          </p>
          <p className="mt-0.5 flex min-w-0 flex-wrap items-center gap-2 text-[0.78125rem] text-muted-foreground">
            <Badge variant="secondary" className="rounded-full text-[0.65625rem]">
              {roleLabel(me.role, isGerman)}
            </Badge>
            <span className="min-w-0">
              {isGerman
                ? "Sitzungen bleiben in diesem Browser 30 Tage angemeldet."
                : "Sessions stay signed in for 30 days on this browser."}
            </span>
          </p>
        </div>
      </div>
      <div className="mt-3 flex flex-col gap-3 border-t border-border pt-3 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex min-w-0 items-center gap-2">
          <Languages className="size-3.5 shrink-0 text-moss" />
          <div className="min-w-0">
            <p id="settings-language-label" className="text-[0.78125rem] font-medium">
              {isGerman ? "Systemsprache" : "System language"}
            </p>
            <p className="text-[0.6875rem] text-muted-foreground">
              {isGerman ? "Oberfläche und KI-Antworten" : "Interface and AI responses"}
            </p>
          </div>
        </div>
        <Select
          value={me.language}
          onValueChange={(value) => {
            void setLanguage(value as "en" | "de").catch((error) =>
              toast.error(error instanceof Error
                ? error.message
                : isGerman
                  ? "Sprache konnte nicht gespeichert werden."
                  : "Language could not be saved."),
            );
          }}
        >
          <SelectTrigger
            aria-labelledby="settings-language-label"
            className="h-8 w-full rounded-full text-[0.75rem] sm:w-[7.75rem]"
          >
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="en">English</SelectItem>
            <SelectItem value="de">Deutsch</SelectItem>
          </SelectContent>
        </Select>
      </div>
    </SettingsSection>
  );
}

function AppearanceSettings({ isGerman }: { isGerman: boolean }) {
  const { theme, setTheme } = useTheme();
  const [mounted, setMounted] = useState(false);

  useEffect(() => setMounted(true), []);

  const options = [
    { value: "light", label: isGerman ? "Hell" : "Light", description: isGerman ? "Helle Arbeitsfläche" : "Bright workspace", icon: Sun },
    { value: "dark", label: isGerman ? "Dunkel" : "Dark", description: isGerman ? "Dunkle Arbeitsfläche" : "Charcoal workspace", icon: Moon },
    { value: "system", label: "System", description: isGerman ? "Folgt deinem Gerät" : "Follows your device", icon: Monitor },
  ] as const;
  const selected = mounted ? (theme ?? "system") : "system";

  return (
    <SettingsSection
      title={isGerman ? "Darstellung" : "Appearance"}
      icon={<Moon className="size-3.5" />}
    >
      <div role="group" aria-label={isGerman ? "Darstellung" : "Appearance"} className="grid gap-2 sm:grid-cols-3">
        {options.map((option) => {
          const Icon = option.icon;
          const active = selected === option.value;
          return (
            <button
              key={option.value}
              type="button"
              disabled={!mounted}
              aria-pressed={active}
              onClick={() => setTheme(option.value)}
              className={cn(
                "flex min-w-0 cursor-pointer items-center gap-3 rounded-xl border px-3 py-3 text-left transition-colors disabled:cursor-wait",
                active
                  ? "border-moss/55 bg-accent text-foreground"
                  : "border-border bg-card text-muted-foreground hover:border-moss/35 hover:bg-accent/45 hover:text-foreground",
              )}
            >
              <span
                className={cn(
                  "grid size-9 shrink-0 place-items-center rounded-full",
                  active ? "bg-primary text-primary-foreground" : "bg-secondary",
                )}
              >
                <Icon className="size-4" />
              </span>
              <span className="min-w-0">
                <span className="block text-[0.8125rem] font-medium">{option.label}</span>
                <span className="mt-0.5 block text-[0.6875rem] text-muted-foreground">
                  {option.description}
                </span>
              </span>
            </button>
          );
        })}
      </div>
    </SettingsSection>
  );
}

function WorkspaceSettings({ isGerman }: { isGerman: boolean }) {
  const members = useMembers();
  const health = useHealth();
  const healthy = health.data?.status === "ok";
  const unavailable = isGerman ? "Nicht erreichbar" : "Unreachable";

  return (
    <SettingsSection title="Workspace" icon={<Database className="size-3.5" />}>
      <dl className="grid gap-x-4 gap-y-3 text-[0.8125rem] sm:grid-cols-[minmax(0,10rem)_1fr]">
        <div>
          <dt className="text-muted-foreground">{isGerman ? "Mitglieder" : "Members"}</dt>
          <dd>
            {members.data
              ? members.data.filter((member) => member.is_active).length
              : members.isError ? unavailable : "…"}
          </dd>
        </div>
        <div>
          <dt className="text-muted-foreground">Server</dt>
          <dd className="flex min-w-0 items-start gap-1.5">
            {health.data ? (
              <>
                <span
                  aria-hidden="true"
                  className={cn("mt-1.5 size-1.5 shrink-0 rounded-full", healthy ? "bg-moss-surface" : "bg-destructive")}
                />
                <span>
                  {healthy
                    ? (isGerman ? "Alle Dienste bereit" : "All services ready")
                    : (isGerman
                      ? "Speicher, Hintergrund-Worker oder Warteschlange brauchen Aufmerksamkeit. Wende dich an den Betreiber dieser Instanz."
                      : "Storage, the background worker or the job queue needs attention. Contact the operator of this deployment.")}
                </span>
              </>
            ) : health.isError ? (
              unavailable
            ) : (
              "…"
            )}
          </dd>
        </div>
      </dl>
    </SettingsSection>
  );
}

export function PasswordSettings({ isGerman }: { isGerman: boolean }) {
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [confirmation, setConfirmation] = useState("");
  const changePassword = useMutation({
    mutationFn: () => api.changePassword(currentPassword, newPassword),
    onSuccess: () => {
      setCurrentPassword("");
      setNewPassword("");
      setConfirmation("");
      toast.success(isGerman
        ? "Passwort aktualisiert. Andere Sitzungen wurden abgemeldet."
        : "Password updated. Other sessions were signed out.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Password update failed."),
  });
  const mismatch = confirmation.length > 0 && newPassword !== confirmation;
  const ready =
    currentPassword.length > 0
    && newPassword.length >= 8
    && newPassword === confirmation
    && !changePassword.isPending;

  return (
    <SettingsSection
      title={isGerman ? "Passwort" : "Password"}
      icon={<KeyRound className="size-3.5" />}
    >
      <form
        method="post"
        className="space-y-3"
        onSubmit={(event) => {
          event.preventDefault();
          if (ready) changePassword.mutate();
        }}
      >
        <div className="space-y-1.5">
          <Label htmlFor="settings-current-password">
            {isGerman ? "Aktuelles Passwort" : "Current password"}
          </Label>
          <Input
            id="settings-current-password"
            type="password"
            autoComplete="current-password"
            className="h-9 rounded-lg"
            value={currentPassword}
            onChange={(event) => setCurrentPassword(event.target.value)}
          />
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1.5">
            <Label htmlFor="settings-new-password">
              {isGerman ? "Neues Passwort" : "New password"}
            </Label>
            <Input
              id="settings-new-password"
              type="password"
              autoComplete="new-password"
              placeholder={isGerman ? "Mindestens 8 Zeichen" : "At least 8 characters"}
              className="h-9 rounded-lg"
              value={newPassword}
              onChange={(event) => setNewPassword(event.target.value)}
            />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="settings-confirm-password">
              {isGerman ? "Neues Passwort wiederholen" : "Repeat new password"}
            </Label>
            <Input
              id="settings-confirm-password"
              type="password"
              autoComplete="new-password"
              aria-invalid={mismatch}
              aria-describedby="settings-password-hint"
              className={cn("h-9 rounded-lg", mismatch && "border-destructive")}
              value={confirmation}
              onChange={(event) => setConfirmation(event.target.value)}
            />
          </div>
        </div>
        <div className="flex flex-col items-stretch gap-3 pt-1 sm:flex-row sm:items-center sm:justify-between">
          <p
            id="settings-password-hint"
            aria-live="polite"
            className={cn("text-[0.71875rem]", mismatch ? "text-destructive" : "text-muted-foreground")}
          >
            {mismatch
              ? (isGerman ? "Die Passwörter stimmen noch nicht überein." : "The passwords do not match yet.")
              : (isGerman
                ? "Eine Passwortänderung meldet alle anderen Sitzungen ab; diese bleibt aktiv."
                : "Changing your password signs out every other session; this one stays.")}
          </p>
          <Button type="submit" size="sm" disabled={!ready} className="h-9 shrink-0 rounded-full px-4">
            {changePassword.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
            {isGerman ? "Passwort aktualisieren" : "Update password"}
          </Button>
        </div>
      </form>
    </SettingsSection>
  );
}

export function AccountDataSettings({ isGerman }: { isGerman: boolean }) {
  const { me } = useAuth();
  const [open, setOpen] = useState(false);
  const [exportPassword, setExportPassword] = useState("");
  const isOwner = me?.role === "owner";
  const exportAccount = useMutation({
    mutationFn: () => downloadAccountExport(exportPassword),
    onSuccess: () => {
      setExportPassword("");
      setOpen(false);
      toast.success(isGerman ? "Dein Datenexport wurde heruntergeladen." : "Your data export has been downloaded.");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Export failed."),
  });

  return (
    <>
      <SettingsSection
        title={isGerman ? "Deine Daten" : "Your data"}
        icon={<FileUp className="size-3.5" />}
        action={(
          <Button
            type="button"
            variant="outline"
            size="sm"
            className="h-7 rounded-full text-[0.75rem]"
            onClick={() => {
              setExportPassword("");
              setOpen(true);
            }}
          >
            <Download className="size-3.5" />
            {isGerman ? "Export laden" : "Download export"}
          </Button>
        )}
      >
        <p className="text-[0.75rem] leading-relaxed text-muted-foreground">
          {isOwner
            ? (isGerman
              ? "Lade eine ZIP-Datei mit deinen Kontodaten, Workspace-Inhalten und gespeicherten Dateien herunter. Passwörter, Schlüssel und Zugangsdaten sind ausgeschlossen."
              : "Download a ZIP containing your account data, workspace content and stored files. Passwords, keys and credentials are excluded.")
            : (isGerman
              ? "Lade eine ZIP-Datei mit deinem Konto und den Daten herunter, die dir persönlich zugeordnet sind. Daten anderer Mitglieder sind ausgeschlossen."
              : "Download a ZIP containing your account and data directly attributed to you. Other members' data is excluded.")}
        </p>
      </SettingsSection>

      <AlertDialog
        open={open}
        onOpenChange={(next) => {
          if (!exportAccount.isPending) setOpen(next);
        }}
      >
        <AlertDialogContent size="sm">
          <AlertDialogHeader>
            <AlertDialogTitle>
              {isGerman ? "Datenexport herunterladen" : "Download your data export"}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {isGerman
                ? "Der Export kann vertrauliche Forschungsinhalte enthalten. Gib deshalb zur Bestätigung dein aktuelles Passwort ein."
                : "The export can contain confidential research material. Enter your current password to confirm this download."}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <form
            method="post"
            onSubmit={(event) => {
              event.preventDefault();
              if (exportPassword && !exportAccount.isPending) exportAccount.mutate();
            }}
          >
            <Input
              type="password"
              autoComplete="current-password"
              autoFocus
              aria-label={isGerman ? "Aktuelles Passwort" : "Current password"}
              placeholder={isGerman ? "Dein Passwort" : "Your password"}
              value={exportPassword}
              onChange={(event) => setExportPassword(event.target.value)}
            />
            <AlertDialogFooter className="mt-4">
              <AlertDialogCancel disabled={exportAccount.isPending}>
                {isGerman ? "Abbrechen" : "Cancel"}
              </AlertDialogCancel>
              <Button type="submit" disabled={!exportPassword || exportAccount.isPending}>
                {exportAccount.isPending
                  ? <Loader2 className="size-3.5 animate-spin" />
                  : <Download className="size-3.5" />}
                {isGerman ? "ZIP herunterladen" : "Download ZIP"}
              </Button>
            </AlertDialogFooter>
          </form>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}

function DangerRow({
  title,
  description,
  action,
  onClick,
}: {
  title: string;
  description: string;
  action: string;
  onClick: () => void;
}) {
  return (
    <div className="flex items-center justify-between gap-3">
      <div className="min-w-0">
        <p className="text-[0.8125rem] font-medium">{title}</p>
        <p className="text-[0.75rem] leading-snug text-muted-foreground">{description}</p>
      </div>
      <Button
        type="button"
        variant="outline"
        size="sm"
        className="h-7 shrink-0 rounded-full text-[0.75rem] text-destructive hover:bg-destructive/10 hover:text-destructive"
        onClick={onClick}
      >
        {action}
      </Button>
    </div>
  );
}

/** `accountOnly` hides workspace-wide actions, which the legal reacceptance gate does not allow. */
export function DangerZone({
  isGerman,
  accountOnly = false,
}: {
  isGerman: boolean;
  accountOnly?: boolean;
}) {
  const { me, signOut } = useAuth();
  const queryClient = useQueryClient();
  const router = useRouter();
  const pathname = usePathname();
  const [wipeOpen, setWipeOpen] = useState(false);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [deletePassword, setDeletePassword] = useState("");
  const isOwner = me?.role === "owner";

  const wipeChats = useMutation({
    mutationFn: () => api.deleteAllRuns(),
    onSuccess: (result) => {
      const count = result.deleted_runs;
      toast.success(count === 0
        ? (isGerman ? "Der Verlauf war bereits leer." : "The history was already empty.")
        : isGerman
          ? `${count} Chat${count === 1 ? "" : "s"} gelöscht.`
          : `Deleted ${count} chat${count === 1 ? "" : "s"}.`);
      void queryClient.invalidateQueries({ queryKey: ["runs"] });
      void queryClient.invalidateQueries({ queryKey: ["projects"] });
      setWipeOpen(false);
      if (pathname.startsWith("/r/")) router.push("/");
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Chats could not be deleted."),
  });
  const deleteAccount = useMutation({
    mutationFn: () => api.deleteAccount(deletePassword),
    onSuccess: () => {
      toast.success(isGerman ? "Dein Konto wurde gelöscht." : "Your account has been deleted.");
      signOut();
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Account deletion failed."),
  });

  return (
    <SettingsSection
      title={isGerman ? "Gefahrenbereich" : "Danger zone"}
      icon={<Trash2 className="size-3.5" />}
      tone="danger"
    >
      <div className="space-y-2.5">
        {isOwner && !accountOnly ? (
          <DangerRow
            title={isGerman ? "Alle Chats löschen" : "Delete all chats"}
            description={isGerman
              ? "Alle Chats und Suchen löschen. Projektordner bleiben erhalten."
              : "Erase every chat and search. Project folders remain."}
            action={isGerman ? "Alle löschen" : "Delete all"}
            onClick={() => setWipeOpen(true)}
          />
        ) : null}
        <DangerRow
          title={isGerman ? "Konto löschen" : "Delete account"}
          description={isOwner
            ? (isGerman
              ? "Diesen Workspace inklusive Dokumenten, Mitgliedern und Schlüsseln löschen."
              : "Delete this workspace, including documents, members and keys.")
            : (isGerman
              ? "Dein Konto aus diesem Workspace entfernen."
              : "Removes your account from this workspace.")}
          action={isGerman ? "Konto löschen" : "Delete account"}
          onClick={() => {
            setDeletePassword("");
            setDeleteOpen(true);
          }}
        />
      </div>

      <ConfirmDeleteDialog
        target={wipeOpen ? {
          title: isGerman ? "Alle Chats löschen?" : "Delete all chats?",
          description: isGerman
            ? "Dadurch werden alle Chats und Suchen im Workspace einschließlich Ergebnissen, Dokumenten und Protokollen dauerhaft gelöscht. Das lässt sich nicht rückgängig machen."
            : "This permanently erases every chat and search in the workspace, including their results, documents and protocols. There is no undo.",
          action: isGerman ? "Alle Chats löschen" : "Delete all chats",
          cancel: isGerman ? "Alles behalten" : "Keep everything",
        } : null}
        pending={wipeChats.isPending}
        onCancel={() => { if (!wipeChats.isPending) setWipeOpen(false); }}
        onConfirm={() => { if (!wipeChats.isPending) wipeChats.mutate(); }}
      />

      <AlertDialog
        open={deleteOpen}
        onOpenChange={(next) => {
          if (!deleteAccount.isPending) setDeleteOpen(next);
        }}
      >
        <AlertDialogContent size="sm">
          <AlertDialogHeader>
            <AlertDialogTitle>
              {isGerman ? "Dein Konto löschen?" : "Delete your account?"}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {isOwner
                ? (isGerman
                  ? "Dadurch wird der gesamte Workspace dauerhaft gelöscht: alle Chats, Projekte, Dokumente, Mitglieder und API-Schlüssel. Gib zur Bestätigung dein Passwort ein."
                  : "This deletes the whole workspace forever: every chat, project, document, member and API key. Enter your password to confirm.")
                : (isGerman
                  ? "Dadurch wird dein Konto dauerhaft aus dem Workspace entfernt. Gib zur Bestätigung dein Passwort ein."
                  : "This removes your account from the workspace forever. Enter your password to confirm.")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <form
            method="post"
            onSubmit={(event) => {
              event.preventDefault();
              if (deletePassword && !deleteAccount.isPending) deleteAccount.mutate();
            }}
          >
            <Input
              type="password"
              autoComplete="current-password"
              autoFocus
              aria-label={isGerman ? "Aktuelles Passwort" : "Current password"}
              placeholder={isGerman ? "Dein Passwort" : "Your password"}
              value={deletePassword}
              onChange={(event) => setDeletePassword(event.target.value)}
            />
            <AlertDialogFooter className="mt-4">
              <AlertDialogCancel disabled={deleteAccount.isPending}>
                {isGerman ? "Konto behalten" : "Keep my account"}
              </AlertDialogCancel>
              <Button type="submit" variant="destructive" disabled={!deletePassword || deleteAccount.isPending}>
                {deleteAccount.isPending ? <Loader2 className="size-3.5 animate-spin" /> : null}
                {isGerman ? "Dauerhaft löschen" : "Delete forever"}
              </Button>
            </AlertDialogFooter>
          </form>
        </AlertDialogContent>
      </AlertDialog>
    </SettingsSection>
  );
}

export default function AccountSettings() {
  const { me } = useAuth();
  if (!me) return null;
  const isGerman = me.language === "de";

  return (
    <div className="mx-auto max-w-3xl space-y-3">
      <ProfileSettings isGerman={isGerman} />
      <AppearanceSettings isGerman={isGerman} />
      <WorkspaceSettings isGerman={isGerman} />
      <PasswordSettings isGerman={isGerman} />
      <TwoFactorSettings />
      <AccountDataSettings isGerman={isGerman} />
      <DangerZone isGerman={isGerman} />
    </div>
  );
}
