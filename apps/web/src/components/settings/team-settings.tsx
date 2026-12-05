"use client";

import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Loader2, UserPlus, Users } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { roleLabel, SettingsSection } from "@/components/settings/settings-section";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { useMembers } from "@/hooks/queries";
import { api } from "@/lib/api";
import { useAuth } from "@/lib/auth";

export default function TeamSettings() {
  const { me } = useAuth();
  const isGerman = me?.language === "de";
  const canInvite = me?.role === "owner";
  const queryClient = useQueryClient();
  const { data: members, isLoading } = useMembers();
  const [email, setEmail] = useState("");
  const [temporaryPassword, setTemporaryPassword] = useState("");
  const [role, setRole] = useState<"member" | "owner">("member");
  const add = useMutation({
    mutationFn: () => api.addMember(email.trim(), temporaryPassword, role),
    onSuccess: (member) => {
      setEmail("");
      setTemporaryPassword("");
      setRole("member");
      void queryClient.invalidateQueries({ queryKey: ["members"] });
      toast.success(isGerman
        ? `${member.email} wurde zum Workspace hinzugefügt.`
        : `${member.email} added to the workspace.`);
    },
    onError: (error) =>
      toast.error(error instanceof Error ? error.message : "Member could not be added."),
  });
  const ready = email.includes("@") && temporaryPassword.length >= 8 && !add.isPending;

  return (
    <div className="mx-auto max-w-3xl space-y-4">
      <SettingsSection title={isGerman ? "Workspace-Mitglieder" : "Workspace members"} icon={<Users className="size-3.5" />}>
        {isLoading ? (
          <Loader2 className="size-4 animate-spin text-muted-foreground" />
        ) : members?.length ? (
          <div className="space-y-1.5">
            {members.map((member) => (
              <div key={member.id} className="flex items-center gap-3 rounded-xl border border-border px-3.5 py-2.5">
                <span
                  aria-hidden="true"
                  className="grid size-7 shrink-0 place-items-center rounded-full bg-gradient-to-br from-moss-surface to-pine font-mono text-[0.6875rem] text-ivory"
                >
                  {member.email.slice(0, 1).toUpperCase()}
                </span>
                <p className="min-w-0 flex-1 truncate text-[0.8125rem] font-medium">{member.email}</p>
                <Badge variant="secondary" className="rounded-full text-[0.65625rem]">
                  {roleLabel(member.role, isGerman)}
                </Badge>
                {member.is_active ? null : (
                  <Badge variant="outline" className="rounded-full text-[0.65625rem]">
                    {isGerman ? "inaktiv" : "inactive"}
                  </Badge>
                )}
              </div>
            ))}
          </div>
        ) : (
          <p className="text-[0.75rem] text-muted-foreground">{isGerman ? "Keine Mitglieder gefunden." : "No members found."}</p>
        )}
      </SettingsSection>

      {canInvite ? (
        <SettingsSection
          title={isGerman ? "Mitglied hinzufügen" : "Add member"}
          description={isGerman ? "Teile das temporäre Passwort über einen getrennten sicheren Kanal." : "Share the temporary password through a separate secure channel."}
          icon={<UserPlus className="size-3.5" />}
        >
          <form
            method="post"
            className="space-y-3"
            onSubmit={(event) => {
              event.preventDefault();
              if (ready) add.mutate();
            }}
          >
            <div className="grid gap-3 sm:grid-cols-[1fr_1fr_8rem]">
              <div className="space-y-1.5">
                <Label htmlFor="team-email">Email</Label>
                <Input
                  id="team-email"
                  type="email"
                  autoComplete="off"
                  placeholder="colleague@university.edu"
                  className="h-9 rounded-lg"
                  value={email}
                  onChange={(event) => setEmail(event.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="team-password">{isGerman ? "Temporäres Passwort" : "Temporary password"}</Label>
                <Input
                  id="team-password"
                  type="password"
                  autoComplete="new-password"
                  placeholder={isGerman ? "Mindestens 8 Zeichen" : "At least 8 characters"}
                  className="h-9 rounded-lg"
                  value={temporaryPassword}
                  onChange={(event) => setTemporaryPassword(event.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="team-role">{isGerman ? "Rolle" : "Role"}</Label>
                <Select value={role} onValueChange={(value) => setRole(value as "member" | "owner")}>
                  <SelectTrigger id="team-role" className="h-9 w-full rounded-lg"><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="member">{roleLabel("member", isGerman)}</SelectItem>
                    <SelectItem value="owner">{roleLabel("owner", isGerman)}</SelectItem>
                  </SelectContent>
                </Select>
              </div>
            </div>
            {role === "owner" ? (
              <p className="text-[0.71875rem] text-muted-foreground">
                {isGerman
                  ? "Inhaber verwalten Mitglieder und Webhooks und können den gesamten Workspace löschen."
                  : "Owners manage members and webhooks and can delete the whole workspace."}
              </p>
            ) : null}
            <Button type="submit" size="sm" className="rounded-full" disabled={!ready}>
              {add.isPending ? <Loader2 className="size-3.5 animate-spin" /> : <UserPlus className="size-3.5" />}
              {isGerman ? "Mitglied hinzufügen" : "Add member"}
            </Button>
          </form>
        </SettingsSection>
      ) : (
        <p className="text-[0.75rem] text-muted-foreground">
          {isGerman ? "Nur Inhaber des Workspace können Mitglieder hinzufügen." : "Only the workspace owner can add members."}
        </p>
      )}
    </div>
  );
}
